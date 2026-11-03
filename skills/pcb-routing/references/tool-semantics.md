# PCB Routing Tool Semantics

This document holds only what spans more than one tool: how their outputs chain, what a field
means in domain terms, which sequences are legal, and where the capability boundary is.

It deliberately does **not** list the available tools or restate their parameters. That list is the
MCP server's, and it is the only copy that cannot go stale: the server publishes each tool's name,
description and complete input schema through `list_tools` (a loaded tool definition is the full
schema; do not re-fetch it) and gates visibility by skill profile; `get_tool_input_schema` is only
for a tool the profile or workflow phase hides. Every failure is one error envelope (`success:
false`, `error_code`, `message`, `reason`, and a structured `recovery_action` `{kind, operation,
arguments}`) returned as an `isError` result; a rejected argument's `recovery_action` names
`get_tool_input_schema`. Discover tools there, and read this file for
the semantics no single schema can carry.

For workspace entry, artifact reading, mutation envelopes, freshness and publication semantics, read
`../../pcb-generation/references/tool-semantics.md`. This file assumes a bound, fresh candidate and
covers only what happens to copper on it.

## Discovery order

Call `pcb_generation_capabilities` before planning anything — it reports the exact supported
routing operations, via types and limitations of the running build, which is what decides whether a
task is in scope. Then read the tool's own published input schema rather than probing payload
variants.

Every routing operation is a **plan/apply pair**: the `plan_*` tool is read-only and returns a
hash-bound plan, and the matching `route_*` / `repair_*` tool applies that same plan to a workspace
after revalidating the hashes. Plan first, inspect the result, then apply; an apply tool is never
the first call. A plan survives other applies while its neighbourhood holds: the objects within
2 mm of the copper it adds or the footprints it moves, everything on its nets, and the objects it
targets must be unchanged since the board it was solved against (design rules and placement
constraints stay bound exactly). A plan with zone, outline or keepout operations needs the exact
board.

## Routing parameters

Routing parameters are `track_width_mm`, `clearance_mm`, `grid_mm`, layer, expansion budget, and
optional through-via permission/geometry/cost. They are planner arguments only: width, clearance and
via geometry are fields of `rules`, grid, budgets and via cost fields of `search`, and every apply
replays the planner's `plan_id` without re-solving. Set `layer="auto"` with `allow_vias=true` only when
the project rules permit both copper layers and the supplied via geometry. With `allow_vias=false`,
`layer="auto"` collapses to the single copper layer every selected pad shares, and fails closed when
no such layer exists — a two-layer plan with no legal transition is not a routable problem. On a
two-layer board `allow_vias=false` is a pathological setting, not a conservative one: with it as
the only variable the single-layer run measured 18× slower and routed less
(`measured-evidence.md` §E3).

`grid_mm` is the highest-leverage routing parameter on a board with fine-pitch escapes — it decides
whether a legal centreline lands on a lattice point at all, and every `geometry` verdict is stated
relative to it. Start at roughly (smallest selected pad pitch) / 4, and prefer a coarse full-board
pass followed by a fine pass over only the nets that failed, rather than a fine grid board-wide
(`measured-evidence.md` §E4).

Track width, clearance and via geometry resolve in three tiers — `explicit` → `project_netclass`
→ `builtin_default` — and every routing receipt reports which tier produced each number under
`design_rules.sources`. Omit them to inherit the netclass (0.6/0.3 on the test board); an
explicit value always wins. Read `design_rules.sources` rather than assuming: a value reported as
`builtin_default` means no `.kicad_pro` was found beside the board, and the builtin 0.8/0.4 is
out of spec for most projects. An oversized via passes DRC silently when the board's
`min_via_diameter` is below it (0.5 vs 0.8 on the test board), so nothing catches it downstream.

Netclass width is a **target**, not a hard floor: a fine-pitch connector is not made unsolvable by
`netclass_width >= pitch`, because the escape can neck (recorded `necked: true`) or exit
outward/perpendicular to the pin row at full width. Read a width-bound failure's escape direction
before treating the net as unroutable (see `skills/pcb-routing/SKILL.md` rule 1 / Workflow step 4).

Ordinary-signal routing is **octilinear (45-degree) by default**: the A* action set is 8-direction
and `allow_diagonal` now defaults to `true`, so a stock call emits 45-degree legs. Pass
`allow_diagonal=false` explicitly for the orthogonal opt-out. A `style_profile` still overrides
`allow_diagonal` when its `search_actions` name it. The general diagonal action set is **not** the
fine-pitch escape staircase: the J1-class "45° exit" (45-degree escape out of a dense pad array)
remains open work, so a fine-pitch array that needs a diagonal escape may still fail or route
orthogonally — read the failure's escape direction before treating the net as unroutable.
Multi-pad and negotiated tools accept `topology_strategy`; the response reports what ran in
`topology_resolution` (`strategy`, `roots`, `root_sources`, `euclidean_mst_nets`, `ran_by_net`, ...):

- Roots are per net. A net is rooted at the `source_pad_ids` entry among its pads; a
  `power_track` rail with no such entry is rooted at the workspace power tree's single source pin
  (`power_out`, `external_supply` or `user_confirmed_source` — this is how a connector-fed rail
  gets its source), else at its single `power_out` pad. `root_sources` says which.
- omitted (default) — rooted nets get `source_rooted_tree`, every other net in the same batch
  `euclidean_mst`.
- `source_rooted_tree` — a trunk-and-branch tree grown from each rooted net's root; the batch's
  unrooted nets keep `euclidean_mst` (`euclidean_mst_nets`). Later edges may attach at a
  T-junction to existing tree copper. The trunk routes at rail width; a branch whose sinks are only
  logic or pull-up pins routes at signal width. Refused up front: a source pad on no selected net
  (`source_pad_not_in_selected_nets`), two on one net (`source_pad_ambiguous`), or no rooted net
  at all (`source_rooted_tree_without_source`).
- `euclidean_mst` — deterministic Euclidean MST, pad to pad. It chains nearby pads regardless of
  the parts between them, so on a many-pad rail it can wrap a small part.
- `routed_cost_mst` — a spanning tree from obstacle-aware pair-route costs, probing the k=4 nearest
  neighbours of each pad.

Ordinary routing is also available in the pre-board phase without `Edge.Cuts`. The router derives a
deterministic padded `preboard_search_window` from current footprint envelopes, pads, keepouts,
tracks, and vias. It is only a bounded path-search window, never a guessed board outline or an
edge-access/release result. Existing malformed or partial Edge.Cuts geometry remains fail-closed.

Special nets — differential, length-matched, impedance-controlled, RF, clock, sensitive analog and
high-current — never go through the ordinary routers. They have their own evidence-bound plan/apply
pair, and the apply side refuses until the declared constraints pass.

A `differential_pair` profile routes in the routing engine, in two stages. Each lane first leaves
its pad on its own (vias and a neck allowed) to a pose in the end's merge region —
`max(escape_radius_mm, the end footprints' courtyard)` — then one coupled body joins the poses at
`target_spacing_mm`; no foreign copper may sit between the two lanes of the body. An inverted P/N
order turns back in a U or swaps through fan-out vias (`inversion`: `turn_back` / `via_swap`).
Skew is tuned only when it is past `max_skew_mm` (never below 0.01 mm), and then only back to
half of it, never to zero: a pair already within its budget gets no bumps. Tuning uses 45° bumps
on the shorter lane, each with a top and a gap to the next of three track widths, never lower
than one track width: within the coupling window first, then — only while the skew is still
past `max_skew_mm` — on its fan-outs and with taller body bumps
(`skew_sources` attributes corners, fan-outs and bumps). A CAN, RS-485 or LIN pair only reports a
skew past its limit; any other pair fails on it. A body that does not fit names what stands
between the ends (`failure_evidence.blocking_objects`). Every `differential_pair` profile states
`coupling`: `continuous` keeps the pair coupled end to end; `independent_fallback_allowed` (a
low-speed CAN, RS-485 or LIN pair whose source does not require coupling) routes its two lanes as
independent nets when the coupled route does not fit or is more than 10 % longer
(`kind: differential_pair_independent_escape`). Only `coupling` decides it; `evidence_refs` explain
the source and their wording changes nothing. A pair profile without `coupling` is refused.
A pair is always octilinear and its topology is the profile's, so a `differential_pair` plan
refuses `search.allow_diagonal: false` and any `search.topology_strategy` (both still apply to the
other special kinds; omitted `topology_strategy` there is `routed_cost_mst`).

`target_spacing_mm` is the **centre-to-centre** pitch of the two polarities (trace width + gap), not
the gap: a 100 Ω pair of 0.2258 mm width and 0.2032 mm gap is `target_spacing_mm: 0.429`. Entering
the gap there (0.2032) made the pair narrower than its own width, so the planner could only succeed
by necking to 0.167 mm — silently destroying the impedance. The profile's `trace_width_mm` (else the
pair's shared netclass width) is the routed width when `track_width_mm` is omitted.
`minimum_track_width_mm` is the neck width a lane may use to leave a fine-pitch pad.

### Impedance geometry comes from the fabricator

The width and gap behind an impedance-controlled profile come from the fabricator's calculator for
the board's named stackup, never from a generic microstrip formula or a generic FR-4 stackup; a
local formula is only a sanity check. For JLCPCB, `calculate_jlcpcb_l1_differential_pair
{stackup_code, pair_gap_mm, target_impedance_ohm, layer_count, finished_thickness_mm,
outer_copper_oz, inner_copper_oz}` runs JLCPCB's official calculator service and returns the L1
width for a non-coplanar pair over L2. Coplanar routing, inner-layer pairs and single-ended targets
are outside the tool: enter them in JLCPCB's online calculator and record that result the same way.

- Read the stackup, copper weights, signal layer and its one continuous reference plane from
  `pcb-fabrication-profile.json` and the board before calculating. A route that crosses a reference
  split or changes layer has no valid geometry from this result.
- Record the result as `electrical_requirements.calculation_record` next to the
  `electrical_requirements.pairs` width/gap it produced: calculator URL, date, stackup code and its
  finished thickness, every input, width and gap in mm and mil, and a status — `uncomputed` (no
  factory geometry yet), `calculator_sourced` (returned by the official calculator) or
  `manufacturer_confirmed` (order stackup and impedance-test option confirmed with the
  fabricator). The record is a dated cache of a manufacturer result, not a stackup catalog.
- Recalculate after any change to the stackup, copper weight, signal or reference layer, solder
  mask, route form (coplanar or not) or pair gap, and before quoting a later board revision; the
  web service is undocumented and its stackups change.
- Put the geometry in a purpose-specific netclass named for it (for example `MIPI_100R_FCu`),
  assign only the intended nets, and keep ordinary widths in `Default`. A netclass is a routing
  constraint, not proof of impedance control, and neither is the router's
  route quality (see "Current unsupported boundary").

A v1 profile pairs exactly two pads per polarity. A pair with more pads (USB-C A6/B6 duplicates,
an ESD stop) needs `special_routing_profile.v2` `pair_nodes` / `pair_legs`: the legs route one by
one, each accepted leg same-net copper the next may join and an obstacle to the other polarity. A
leg whose two ends are duplicate pads of one footprint within 2.5 mm is a bridge, not a coupled
pair: its two nets route as ordinary nets (`kind: same_footprint_bridge`). Spacing is measured on
the coupled legs only. The v2 `topology` (waypoints, via reservations, layer handoffs) was removed:
a profile carrying it is refused with the fix. `coupled_regions` / `escape_regions` stay
declarations for the pair evaluator and the placement corridors; the router does not read them.

Every pair route runs under the project rules the ordinary routers use: other nets keep the larger
of their netclass clearance and the pair's, and Board Setup `min_hole_clearance` /
`min_hole_to_hole` hold for the pair's tracks against foreign drills and for its via drills against
foreign copper. P against N stays at `clearance_mm`; the pair gap governs it. The whole pair's
copper passes the engine's legality check before a plan is published. The courtyard rules of
`add_local_clearance_rule` apply exactly as for the ordinary routers (`design_rules.local_clearance_rules`
lists them). Do not lower the global `clearance_mm` to get a pair out of a fine-pitch header — that
applies everywhere.

The apply (`route_pcb_workspace_special`) is refused, writing nothing, when DRC rejects the staged
copper or a requested pad stays open (`validation_rejected`, `rejection.check` `drc` /
`connectivity`); it never substitutes another candidate.

## Hard constraints are arguments, not style

`edge_clearance_mm`, `net_clearances_mm`, `net_track_widths_mm` and `zones_block` are hard
constraints and therefore explicit arguments (fields of the planner's `rules`), never style factors —
a profile can never relax them.

- Board-edge clearance is usually specified separately from and larger than copper clearance. The
  resolved margin is `max(0.2 mm tool default, Board Setup min_copper_edge_clearance)`, read from the
  board's `.kicad_pro` on every ordinary, negotiated and special route; `edge_clearance_mm` may raise
  it and is rejected below it. Before this was resolved from the project, a run routed copper
  0.275 mm from Edge.Cuts against a 0.5 mm Board Setup rule — legal to the router, six DRC errors.
- `net_clearances_mm` maps a net (code, name or glob such as `/CSI_*`; an unmatched name fails
  closed) to the clearance that net demands. The clearance applied
  against each obstacle is the **larger** of the two nets' requirements, which is how a netclass rule
  reaches the router: every net whose netclass clearance exceeds the scalar is resolved
  automatically, and a caller map only tightens (per net, the larger value wins). It governs
  copper-to-copper obstacles (pads, tracks, vias); footprint bodies and keepouts are not net-owned
  and stay on the base margin.
- Any error-severity violation whose every cited item belongs to one footprint (a malformed
  library courtyard, a pad against the footprint's own NPTH, its own undersized drills) counts as
  `footprint_intrinsic_count`, not as an error, in workspace DRC deltas and the post-publication
  gate, and pcb-review reports it as a library footprint defect apart from the board's own.
- A `clearance` violation between two pads of **one** footprint (`root_cause.kind =
  footprint_intrinsic_pad_gap` in DRC digests, `footprint_intrinsic_pad_gaps` in workspace DRC
  summaries) is the land pattern's own pitch against the netclass, e.g. a 0.5 mm-pitch VSSOP with
  0.15 mm gaps against KiCad's 0.2 mm Default. No route or placement move clears it; it is a rule
  decision: a footprint-local clearance equal to the measured gap, after checking it is above the
  fabrication floor. KiCad applies the larger of two items' clearances, so this relaxes only
  pad-to-pad inside that footprint.
- `high_speed_keepout` (`nets`: codes, names or globs such as `/CSI_*`) on the negotiated,
  multi-pad and plane-fanout planners keeps every via of another net `keepout_mm` (default 3x the
  widest track of those nets) edge to edge from their copper; `exempt_nets` (default `["GND"]`) are
  exempt, and tracks may still cross. It
  binds only vias placed by that call; the response reports `high_speed_keepout`. Pass it on every
  routing call once MIPI/USB pairs exist, or a later batch drops vias beside them.
- `net_track_widths_mm` maps a net name, code or glob to the track width that net routes at. It
  overrides only the nets it names: every other net keeps its project netclass width, and the
  scalar `track_width_mm` is the fallback for a net in no sized class. A wide power net therefore clears foreign
  copper at its real margin and is written onto the board at its real width, so one negotiated call
  can route power at 0.5mm beside signals at 0.25mm instead of two width-specific passes.
- `zones_block` treats foreign filled copper as an obstacle. Leave it off for a pour that re-fills
  around new tracks — blocking on it would forbid routing that is in fact legal — and turn it on for
  one that must stay intact, such as a split plane.

All four live only on the planner; the apply replays the plan solved under them, so a preview and
its apply cannot answer different questions.

## Naming nets, and the order they route in

`nets` takes net names, `net:<code>` references or bare net codes and the server expands them into
pad groups against the board; `net_pad_groups` takes pad object IDs directly. Supply exactly one of
the two. Expansion refuses an unknown net and a net with fewer than two pads rather than dropping
it, because a silently dropped net is how a routing result comes back looking better than it is.

`route_order` states the detailed routing order as net names or codes. This is a solve-affecting
parameter: the net that routes last competes only for the copper the earlier nets left, so the
order decides which connection loses on a congested board. Nets not named keep their
planner-relative order behind the ones that are, and a `route_order` naming a net that is not being
routed is refused rather than ignored.

Without an explicit `route_order`, `search.route_order_policy` decides, and it defaults to `"auto"`: the
server derives the order from the board and reports the derivation under `route_order_resolution`
(`source: "computed_default"`, the `criterion`, and per-net `footprint_count`, `competitor_count`,
`span_mm`, `score`). The score is `footprint_count * (1 + competitor_count)` — how many footprints
the net spans times how many other selected nets contend for its pad extent — tie-broken by span
and then net code, so it is reproducible and independent of the order the caller listed the nets
in. This is what used to be hand-applied from two separate rules: *long multi-footprint nets first*
(a many-pad signal net spanning several footprints — an enable line running across a regulator to a
switch — detours ~+74% when the power trunks claim its corridor first) and *the channel-critical
net claims the contested layer first*.

`search.route_order_policy="planner"` passes no order and leaves it to the routing engine.

Whichever order is used, the loss moves rather than disappears — compare total
`routed_connection_count`, not one net's length.

## Time budget and plan responses

`time_budget_ms` is bounded by the routing transport timeout (`KICAD_AUTO_ROUTING_TIMEOUT_S`,
default 120 s) minus a 10 s margin. A larger value is rejected with
`error_code: "time_budget_exceeds_transport_timeout"` before any solve; the default is 100000. Above
the ceiling the transport would kill the solve with nothing returned.

Every negotiated and special plan response, in every profile, carries the canonical
`unrouted_connections`: one entry per open connection with pad aliases, `net_name` and
`failure_kind`. Artifacts still hold `expected_open_connections` and `partial_routes`, but
`unrouted_connections` is the key to read. A connection the solver claimed routed but whose plan
copper does not actually connect its pads is listed there with `failure_kind:
"post_solve_disconnected"`, and the plan is `success: false`. A plan whose solve failed is written
with `applicable: false` and no sha256; applying it returns `error_code: "plan_not_applicable"`
and writes nothing.

Apply outcomes: `status` (`previewed`, `committed`, `no_change`; refused applies are errors),
`applied` (true only when committed), `validation.checks` (`drc`, `connectivity` with status and
counts), `effects` (board and rules before/after, op counts), `remaining` (open connections of a
committed partial), `detail.drc_delta` and the `receipt` (`patch_receipt.v2`).

The DRC apply gate measures the delta against the board immediately before this apply
(`detail.drc_delta.baseline_source`), not against the workspace entry. When KiCad cannot produce that
reference, `baseline_source` is `none` (`baseline_unavailable_reason` says why) and every
after-apply finding counts as introduced. It blocks only on error-severity findings attributable to
the apply, or on an unconnected-count increase on nets the apply writes; warnings never block, and
pre-existing findings elsewhere do not. Zone-citing clearance findings against a stale fill are
deferred (`deferred_zone_violation_count`) and are not in
`blocking_newly_introduced_identity_count`.

Every routing apply (`route_pcb_workspace_negotiated`, `_net`, `_signal`, `_multilayer_signal`,
`_special`, `repair_pcb_workspace_*`, `stitch_pcb_workspace_vias`,
`fanout_pcb_workspace_plane_vias`) runs on a staged copy under that gate as a required check, and
all but the via applies also under their connectivity check. A refused apply wrote nothing; it is
an error envelope (`validation_rejected`, or `validation_unavailable` when KiCad could not judge)
naming the check in `rejection.check`, with the staged board's evidence under
`operations/<operation_id>/failure_evidence.json`. A committed apply always has a zero blocking count
and joined target pads (a declared partial: every connection it routed). Placement and raw-edit
applies (`layout_pcb_workspace`, `refine_pcb_workspace_pad_distance`, `apply_pcb_placement_patch`,
`apply_pcb_workspace_patch`, outline/zone/via editors) are staged and journaled too but never
refused by DRC: it is advisory there (`run_drc`), reported in `detail.drc_delta`.

## Copper modes and locked copper

`copper_mode` on the negotiated, multi-pad and net routers:

- `"incremental"` (default) — existing same-net copper stays. The router computes the net's
  connected components from its pads, tracks and vias, routes only the missing connections, and
  removes only what `ripup_object_ids` / `ripup_nets` name. It never removes locked copper.
  A missing connection between two components that carry copper may end on any pad, track or via
  of either: the nearest pad pair and the copper attach points are one candidate set, routed
  cheapest lower bound first (straight distance, plus a via when the ends share no layer), and the
  route with the lowest `length + vias x via cost` wins. So an island whose track ends a few
  millimetres from the other island's copper closes there on the same layer instead of re-drawing
  a path from a pad. The chosen ends are the connection's `incremental_attach`; a failed
  connection lists every tried candidate (with `lower_bound_mm`) under
  `failure_evidence.incremental_candidates`.
- `"replace"` — re-route each selected net from scratch, removing its unlocked copper first.

Incremental metrics separate what the call adds from what it kept: `new_segment_count`,
`new_via_count`, `existing_segment_count`, `existing_via_count`, and
`trimmed_overlap_segment_count` (new segments trimmed where they duplicated existing same-net
copper). New copper with a free end is cut back to the last pad, via or track touching its body
(`trimmed_dangling_segment_count`) and dropped only when nothing touches it
(`pruned_dangling_segment_count`), so the cleanup never disconnects a routed connection. Judge
the call by the `new_*` counts. Replans inside the call (negotiation retries,
salvage) keep the incremental, source-rooted and routed-cost topology of the first solve.

To clear a net without re-routing it, use the patch op `remove_net_copper {net,
include_locked:false, region_mm?, dangling_only:false}`; it expands server-side into exact removals
and reports them under `macro_receipts`. `dangling_only:true` removes only what KiCad DRC calls
dangling, repeated to a fixpoint:

- a track is dangling when one end touches no other same-net copper (track body or end, via, pad,
  zone fill); one item touching both ends counts once, and a track lying inside one pad is never
  dangling. Removing it can free the next track, so a stub chain is pruned back to the pad, via or
  branch it hangs from, wherever that chain starts (a pad, connected copper, another track's body);
- a via is dangling when everything it touches is on one copper layer, so a via left with only an
  inner plane (or only tracks on one layer) goes too;
- a track that is dangling only beyond a T (another track ending on its body, a via, pad or zone
  fill under it) is trimmed back to its last attachment (receipt `trimmed_aliases`, emitted as
  `remove_track` + `add_track`), never removed, so the T survives. A dangling arc, or a track that
  alone carries a T, is left and listed in `kept_dangling_aliases`.

Redundant copper that touches same-net copper at both ends (a parallel duplicate, a loop) is not
dangling and stays.

Locked copper (KiCad `(locked yes)`) survives every mode. With incremental routing, locking is a
rare tool for a designer fixture that must also survive a `replace`, not a routine step:

- lock on creation with `locked: true` on `add_track` / `add_arc_track` / `add_via`;
- lock or unlock existing copper with `{"op": "set_copper_locked", "target": {"object_id":
  "<track/via alias or id>"}, "arguments": {"locked": true}}` (`locked` defaults to true);
- rip-up tools and `remove_net_copper` (unless `include_locked:true`) leave locked targets alone.

## Pin-access reservation

The router always keeps a soft escape corridor at every unconnected pad on the board, selected net
or not, priced as a negotiable resource. A commit that would seal a foreign pad
(no remaining exit) is refused. The failure is `failure_kind: "enclosure"` with `enclosed_pad`
(alias) and `enclosing_net`, and the response lists all of them under top-level `enclosures`.
"Exit" follows the request's neck rule (`escape.allow_neckdown`, default on): a pin-field pad
that only a neck can leave, such as a sense pin between two wide motor outputs, keeps that neck's
corridor and counts as open while the neck still fits, so wide neighbours route beside it. The
repair is to route the enclosed net first or in the same batch, or to move the small part the
enclosing net wraps. Because of this reservation, large negotiated batches are preferred over many
small ones: negotiation shares congestion history only inside one call.

## Thermal-spoke reservation

A pad joined to a same-net zone by thermal relief connects through spokes, `thermal_bridge_width`
wide, crossing the zone's `thermal_gap` along the pad axes (45 degrees off them for a round pad).
KiCad drops a spoke whose landing is knocked out by foreign copper (zone `clearance`) or left
thinner than `min_thickness`, and DRC reports `starved_thermal` when fewer than the project's
`min_resolved_spokes` (Board Setup, default 2) survive. A clearance-legal track can remove that
room, and pin-access reservation only protects pads of the nets being routed.

The router therefore always models the spokes of every thermally
connected pad of a zone's net (zone `pad_connection`, a pad or footprint `zone_connect` override,
pad thermal gap/width/angle overrides) on the board after the call's rip-up. A spoke is *viable*
when its body keeps a `min_thickness` strip clear of foreign copper, a `min_thickness` fill disk
fits at KiCad's test point (inside the zone, clear of foreign copper, pour keepouts and the board
edge clearance), and that fill reaches the open pour or other copper of the zone's net rather than
an enclosed pocket. The best `min(viable, min_resolved_spokes)` spokes of each pad (open pour
first, then roomier) become hard obstacles for every other net: a capsule from the pad edge
across the gap and one `min_thickness` into the fill, kept clear by the larger of the zone and
route clearances. Spare spokes stay free.

- `metrics.thermal_spokes_reserved` counts the reserved spokes. The plan predicts no starved
  thermals; DRC after the fill is the judge.
- A connection blocked by a reserved spoke names a blocker `kind: "thermal_spoke"`,
  `violation: "thermal_spoke"` (the plan artifact's object id `thermal_spoke:U5.3@F.Cu` gives the
  pad and layer): route another way, or change that pad's or zone's connection to solid.

Limits: the model reads pad copper as its bounding box (custom pads included), ignores `.kicad_dru`
thermal overrides and zone priority beyond "a same-net solid zone wins", and does not count a
same-net track into the pour as a spoke (KiCad does), so it can reserve where KiCad would not need
it. On the sc035hgs board it agreed with KiCad on 63 of 64 spokes after a refill; the one miss
called a spoke dead that KiCad kept (the safe direction). Every router and the coarse
global planner use the reservation. Evidence: `measured-evidence.md` §E16.

## Local clearance rules

The patch op `add_local_clearance_rule {footprint, clearance_mm, layers?}` writes an
`intersectsCourtyard` clearance rule for that footprint into the candidate `.kicad_dru`. Routers and
DRC honour it; `read_pcb_design_rules` lists it under `local_clearance_rules`. It is refused below
the project minimum clearance with `local_clearance_below_fab_floor`. It relaxes copper clearance
only: routers and planners still keep Board Setup `min_hole_clearance` between foreign copper and
every drill, so a thin-ring via inside the courtyard needs no oversizing. It is a rule decision that
needs confirmation, and it reaches the active project only through
`publish_pcb_candidate_to_active(include_project_rules=true)`.

Use it for a connector pin field whose pads cannot escape at the nominal width under the board
clearance (e.g. 0.35 mm rails on a 0.5 mm pitch at 0.2 mm clearance need 0.55 mm; at 0.1 mm local
clearance they fit). A router failure `failure_kind: "pin_field_width"` reports
`fitting_width_mm`, `clearance_for_nominal_mm` and a hint naming this op, and
`plan_pcb_power_distribution` warns `width_exceeds_pin_field` (with the pad alias) before routing.
That check prices a pin by its nearest copper neighbour on the same footprint (paste-only apertures
are ignored) and uses this rule's clearance when the footprint has one
(`pin_field_check.local_clearance_mm`).
Prefer the rule over neckdown or hand stubs; a neck refusal reports `neck_decision` with its reason.

The sanctioned hand copper is a locked escape stub after this rule (and the router's own neck)
failed for that pad. Any other hand-drawn copper that bypasses a planner refusal is outside the
workflow.

## Via tiers

The standard via is the Default netclass via (the fabrication profile's `via_tiers.standard`).
The profile's pre-approved fine via is never chosen at routing time: the placement gate decides
which nets need it and `assign_fine_vias` writes them into the candidate `.kicad_dru` as the
`kicad_auto_fine_via` rule (pcb-displacement "Via tiers"). Every router reads that rule: the
negotiated, two-pad and multi-pad routers, the global planner, plane fan-out and stitching drop
the fine via on exactly those nets, and the special router uses it when every selected net has
it. Responses name them under `design_rules.fine_via` (plans: `fine_via`, with pads and reasons).
DRC admits the fine via only on those nets, so never hand-place it elsewhere, never set it as a
netclass via, and never go below it: a closed field is a user decision, not a routing knob.

With a fine tier configured, every plan tool that can drop vias on the workspace candidate
(two-pad, multilayer, multi-pad, negotiated, global, special, plane fan-out, stitching and the
placement-repair planners when `allow_vias`) refuses until the assignment is settled:
`fine_via_assignment_pending` (the gate's nets are not the rule's yet; `fine_via_assignment`
lists `pending_nets`/`nets_to_remove`) or `fine_via_assignment_unverified` (no placement-gate
verdict for the current footprints and rules, e.g. after a move). Both carry a `recovery_action`
that calls `apply_pcb_workspace_patch` with `assign_fine_vias`: apply it without asking, then plan
again. Routing
copper never makes the verdict stale; footprint moves, swaps and rule changes do.

## Netclass rules

Routers resolve netclass width, clearance, via and differential-pair geometry from the candidate
`.kicad_pro`. Change them with the patch op `set_netclass_fields {netclass, fields, create?,
copy_from?, patterns?}` (fields, floors and receipts:
`../../pcb-generation/references/tool-semantics.md` "Netclass rules"), never by editing the file.
A value below its Board Setup floor refuses the patch with `netclass_below_fab_floor`. Never answer
that by relaxing a floor. The change keeps the workspace fresh, but a route plan binds the rules it
was solved under. Any `plan_id` replay solved before the change is
refused with "routing plan was solved under different project design rules"; plan again.
Existing copper keeps its width. To move routed tracks to a new class width, put
`update_track_width` ops in the same patch: the rules are written first, so that patch's DRC
already runs under them.

## Plane layers and plane fan-out

A plane exists only if the layer table says so. Declare `stackup.layers[].plane_role`
(`ground_plane`, `power_plane`, `plane` or `signal`) in the fabrication profile and apply it with
`apply_pcb_fabrication_profile` (active board, pcb-generation rule 1 exception); it retypes the
layer `power`. A layer called a reference plane only in prose but typed `signal` is an ordinary
routing layer. Without a zone the default four-layer convention applies (`In1.Cu` GND, `In2.Cu`
power; a plane layer whose zones mix nets is a generic plane, never the default); once a plane layer carries a zone, only that zone's nets may use it. An ordinary signal
explicitly routed onto a plane layer fails closed with `PlaneLayerReservedError`.

The net classifier gives each plane-class row a `plane_mode`: `plane_connected` (the net owns a pour
on a plane-role layer) or `power_track` (a rail carried by tracks). Routing a `plane_connected` net
pad to pad is refused with `plane_net_use_fanout`.

`plan_pcb_plane_fanout(board_path, net_name, pad_aliases?, max_reach_mm=2, ...)` plans how a plane
net's SMD pads connect to its pour; `fanout_pcb_workspace_plane_vias(workspace_path, plan_id,
dry_run=true)` replays it:

- a dogbone via at the pad edge (same-net clearance 0), on a stub of width min(pad minor
  dimension, 0.5 mm) unless `track_width_mm` is given; via size from the netclass;
- every stub is octilinear: straight on a 0/45/90° ray from the pad centre or a 45° dogleg
  (`stub_segments: 2`), never any-angle. A via site no octilinear stub reaches is not a site; when
  none fits the pad is `unserved` with `stub_*` counts in `blocked_by`;
- a decoupling capacitor always gets its own via, placed on the side facing the partner-net via, to
  keep loop area small;
- other same-net pads within `cluster_mm` (1.5) may share one via or be joined to each other;
- sites are checked against foreign pads, tracks, vias, drill spacing, keepouts and the Board Setup
  edge. Foreign copper keeps the copper clearance from the via ring and Board Setup
  `min_hole_clearance` from its drill (and from every foreign drill), so a thin-ring via (0.3/0.15)
  sits further out than the copper clearance alone suggests. `high_speed_keepout` (`nets`: codes,
  names or globs; `keepout_mm`, default 3× their width) keeps new vias and stubs away from MIPI/USB
  pairs; its `exempt_nets` defaults to `["GND"]`, so the fanned-out reference net itself is not
  kept out;
- no via and stub may seal another net's pad: the router's enclosure check (the one negotiated
  routing applies, at each net's own width or neck) judges the planned groups in order. A pad
  whose cheaper site would seal one reports `seal_avoided` with the pads it kept open; a pad with
  no site that does not seal is `unserved` with `reason: "seals_pad"` and `would_seal` (a
  SOT-23-6 GND pin whose only sites sit between the pin rows, beside a +5V pin a routed pair already
  boxes in). Connect such a pad another way (its outer pour, or route the sealed net first);
- pads are keyed by unique alias. Duplicate pad numbers on one footprint appear as object aliases
  (`J1.obj1`, `J1.obj4`); an ambiguous `J1.9` in `pad_aliases` errors and lists them;
- each pad is reported `planned`, `already_served`, `degraded` (stub longer than
  `degraded_stub_mm`, 1.0) or `unserved` with a `reason`. `already_served` means real copper
  reaches a via or the plane, nothing weaker: each fill island counts on its own, so a pad on an
  outer-pour fragment with no via is planned, not served. The plan ends with `fill_zones`. Plan and apply
  receipts carry a bounded `plane_fanout` summary listing only non-`planned` rows. The apply uses
  the routing DRC gate: a blocking `drc_delta` refuses it (`validation_rejected`, nothing written);
  stitching applies behave the same.

Run it right after the plane zones and pairs, before ordinary signals take the space next to the
pads. Fix `degraded` and `unserved` pads (move a part, clear a site) rather than routing them pad to
pad; a 2–3 mm GND stub adds nH of loop inductance.

## The pilot-pass precondition

`plan_pcb_negotiated_routes` refuses a solve over
more than **3 nets** unless a pilot has been recorded with the same routing parameters whose nets are a subset of the
solve's nets.
The refusal is `success: false`, `error: "pilot_pass_required"`, with `net_count`,
`pilot_max_nets`, `board_sha256` and a `remedy`; nothing is solved and nothing is mutated.

A solve at or under 3 nets records itself as the pilot, with a verdict read from its own outcome —
`viable` when it succeeded and did not stop on `time_budget_exhausted`, `rejected` otherwise. There
is no argument that asserts viability, so a pilot cannot claim a result its solve did not produce,
and a *rejected* pilot still satisfies the gate: the gate's requirement is that the parameters were
measured, not that they passed. A passing call reports the `pilot` block (`satisfied`,
`pilot_verdict`, `satisfied_by` naming the pilot's plan artifact).

The ledger lives at `.kicad-auto/routing-evidence/pilots.json` beside the board and is keyed by the
routing parameters plus the pilot's nets (which must be a subset of the solve's), not the board hash, so a pose nudge or an unrelated patch no longer
re-arms it. Changing a solve-affecting parameter does. Pilot budget recommendations are capped at the
transport ceiling. A `plan_id` replay is exempt, because the plan it replays was gated when it was
solved.

## Connectivity verdicts are cross-checked against DRC

`report_pcb_open_connections` returns `drc_cross_check` on every call. It compares its own open-net
set against the last DRC recorded for the same board directory
(`.kicad-auto/routing-evidence/drc-latest.json`, written by `read_pcb_drc_report`) and reports:

- `agree` — both name the same nets;
- `disagree` — with `checker_only_nets`, `drc_only_nets`, `authority: "drc"` and a `warning` that is
  also surfaced at the top level of the response. `checker_only` is the known false-positive mode
  (this traversal splitting a net into phantom components over sub-0.1 mm segments); `drc_only`
  means this report missed a real open;
- `stale_drc_evidence` — the recorded DRC ran against a different board hash, so it cannot
  adjudicate. No divergence is claimed in either direction;
- `no_drc_evidence` — nothing recorded yet, so the report is not adjudicable. One
  `read_pcb_drc_report` makes it so.

The traversal joins vias through filled inner-plane zones, so a via landing on a filled plane of
its net counts as connected to it. `drc_cross_check` is scoped to the `nets` filter: DRC opens on
nets outside the filter are not a disagreement.

The cross-check never runs DRC itself — a 4–5 s shell-out inside a read-only report would make a
cheap tool expensive. It only reads what a previous DRC already recorded.

**Connectivity truth.** KiCad DRC `unconnected_items` and the apply receipt's
`validation.checks.connectivity` / connectivity-artifact `pad_checks` are authoritative. `plan.routed_
connections` lists what the planner drew, not what is connected (the `Net-(U1-EN)` bridge was listed
there while the apply reported `connected: false`). `check_pcb_target_pad_connectivity` walks
specific surviving objects, so on a net with redundant or overlapping same-net copper it can report a
false negative; when it disagrees with DRC, trust DRC and note the checker result instead of ripping
working copper. That checker does not cover filled-zone copper; for a zone-carried net the evidence
is DRC.

**Zone-fragment opens.** An `unconnected_items` record that cites the same zone twice
(`Zone [GND] on TOP` ↔ `Zone [GND] on TOP`, at the zone's anchor, not at either island) is one
pour filled as islands that are separate copper clusters of its net: typically a fragment held only
by a pad, with no via or track back. It is a real open. Every gate counts it as kicad-cli does
(`unconnected_item_count`, `after_unconnected_count`, `unconnected_count`), tags it
`kind: "zone_fragment"`, and reports `zone_fragment_unconnected_count`. On a fresh fill the apply's
`drc_delta.zone_fragments` and `read_pcb_drc_report`'s `zone_fragments` locate each split:
`zone` alias, and per fragment its `fills` (`layer`, `area_mm2`, `bounds_mm`), the `pads` it carries
and its `via_count`. `located: false` (`zone_fill_is_one_cluster`) means the board model sees one
piece where KiCad does not: trust DRC and render the zone. A refill never joins a fragment: tie it
to the net (plane fan-out of its pads, or a via inside it) or change the pour. On a stale fill it is
deferred with the other zone-citing opens; it blocks an apply only as an open increase on a net the
patch writes, and blocks the final DRC, publication and pcb-review like any open.

## Explaining an obstacle

`explain_pcb_obstacle` returns the keep-out the routing engine enforces around one board object,
from the same legality check every route passes, so it cannot disagree with what the search
tested. One row per copper item the object owns (a footprint owns its pads, their reserved thermal
spokes and its keep-outs), per layer and per rule (`clearance` including courtyard rules,
`thermal_spoke`, `hole_clearance`, `keepout`): `required_mm` and the region a track *centre* of
`net` may not enter — the true shape (`circle` / `segment` / `polygon`) grown by `radius_mm` or
`inflate_mm`, plus its box `blocked_rect_mm`. Rules resolve like a plan's (project netclasses);
pass the failing plan's `net` and any explicit `track_width_mm` / `clearance_mm` it used.
`modelled:false` means the object is not an obstacle to that net. This is what a
geometry-shaped failure should be diagnosed with instead of reading pad size and rotation out of
the `.kicad_pcb` and back-solving a half-width from DRC's `actual` figure.

## Congestion diagnosis

`report_pcb_congestion_region` is the region-level complement to the two per-object explain tools:
`explain_pcb_connection_spatial_context` names **one** corridor while a cluster of failing
connections is decided by their *shared* geometry. Call it when a negotiated route fails and the
grid-refinement ladder is exhausted, scoped to the failing nets or a region, to get the actual
congested-region geometry before choosing a repair (SKILL.md operating rule 14).

`nets` filters by net name / `net:<code>` / bare code (omitted = every net with an open
connection). `region` is a circle `{cx, cy, radius_mm}` or a rectangle
`{min_x, min_y, max_x, max_y}`; only connections whose corridor rectangle intersects it are in
scope. `track_width_mm` / `clearance_mm` resolve from the project's `.kicad_pro` Default netclass
when omitted (per-net netclass widths applied per connection); `margin_mm` inflates the corridor
rect exactly as `explain_pcb_connection_spatial_context` does. `max_open_connections` bounds how
many connections get the full corridor/window analysis (`sealed`/`tight` first); `max_objects`
bounds the intersecting-object list per connection. It is read-only and never modifies the board,
and every object is named by its human alias (`reference.number` pads, `reference` footprints,
compact `track:/via:` ids) — never a raw `segment:<uuid>`/`kicad_uuid`.

The response is `pcb_congestion_region.v1` and returns three bounded lists:

- `congested_regions[]` — proximity clusters of open required connections (corridor rects within
  ~1 mm), each with `bbox_mm` / `center_mm`, the `nets` and `footprints` involved, an aggregated
  `verdict` (`sealed` wins, then `tight`, then `pass`), `sealed_count` / `tight_count` /
  `pass_count`, and `connections[]` (the open-connection ids inside).
- `open_connections[]` — per analyzed open connection: `connection_id`, `from`/`to` pad aliases,
  `from_pos_mm`/`to_pos_mm`, `distance_mm`, `reason`, `track_width_mm` (per-net width),
  `required_width_mm` (width + 2*clearance), `corridor_rect_mm`, `verdict`
  (`pass`/`tight`/`sealed` as `explain_pcb_connection_spatial_context` defines them;
  `unavailable` with `reason_code: "provider_failed"` when the per-connection engine analysis
  failed), `available_window_mm`, `min_clearance_mm`, `placement_variable_hint`,
  `blocked_object_count`, and `primary_blockers[]` (bounded to 3, each with `alias`, `kind`,
  `net_name`, `layer`, `shape`, `blocked_rect_mm`, `width_mm`, `owner_footprint_reference`, and —
  enriched for `sealed`/`tight` connections — `clearance_mm`).
- `congestion_points[]` — crossing/competition points where multiple connections' corridor
  rectangles overlap: `center_mm`, the merged `connection_ids` / `nets`, and `severity`
  (`crossing` when the two pad-to-pad centerlines actually intersect, `competition` when only the
  inflated corridors compete).

The `counts` block reports how many were analyzed and whether the response was truncated, and
`scope` carries the resolved net codes and the width/clearance tier sources. Rule 14's decision
ladder reads these fields directly: a `primary_blockers[]` net that also holds copper on another
layer (the spatial context's `layer_handoff`) drives the rip-and-re-route repair,
`placement_variable_hint: true` drives a bounded displacement proposal, and an otherwise
unactionable `sealed` verdict is itself the placement-invariant evidence.

## Global planning

The global planner is read-only: a coarse PathFinder over board cells (`coarse_grid_mm`; 0 derives a
quarter of the finest pitch among the selected pads) on the requested layers (default the two outer
layers). A cell's capacity for a net is how many of its tracks (width plus netclass clearance
apart) cross it, a cell boundary's how many run from one cell centre to the next, a via site's how
many of its vias fit — each judged by the same legality check the detailed router uses, so every
rule it obeys (netclass widths and clearances, the board-edge margin, courtyard clearance rules,
keepouts, Board Setup hole clearance and hole-to-hole, the fine via of a fine-via net) shapes the
capacity. Cells close to a connection's own pads always let it through: the detailed router owns
the escape. Each net is a Euclidean MST of its pads; rounds re-route every net with the overflow
history grown, up to `max_iterations`, and keep the least overflowed round. A positive `capacity`
caps every free cell, boundary and via site. The planner also reports, per pad, the free lanes
leaving it in each direction against its tree degree (`pad_escape`, deficits in
`layout_feedback.pad_escape_deficits`). Corridors and capacity are guidance for layout scoring and
net ordering; they emit no patch operations and replace no detailed routing, DRC or connectivity
evidence. Callers must explicitly select ordinary signal pad groups. A connection with no coarse
path at all fails the plan (`not_found`, `layout_feedback.unreached_connections`).

`overflow_resource_feedback` is keyed exactly as the `resource_feedback` input expects
(`node:<layer>:<x>:<y>`, `edge:<layer>:<x1>:<y1>:<x2>:<y2>`, `via:<x>:<y>`), so a caller running
several rounds on one grid can hand it straight back. That is how a multi-round repair keeps what
it learned instead of rediscovering the same congestion every round — which is also what stops a
sequence of local repairs from pushing one problem around the board.

## Negotiated detailed routing

The negotiated planner routes the batch together (PathFinder): other batch nets' new copper is
priced, not an obstacle, and every round reroutes the nets in overused cells with the congestion
history grown, until nothing is overused or the rounds or time run out; a batch that does not
converge keeps the least contested routes and reports `congestion_hotspots`. Each connection first
tries a clean octilinear shape (straight, L, Z) between its ends and falls back to an A* over the
octilinear lattice, halving the grid down to its floor before a geometry verdict. Pin-access
corridors of unconnected pads and the thermal spokes above are reserved throughout.
`metrics.negotiation_stop_reason` says why it stopped (`converged`, `max_rounds`,
`repeated_state`, `time_budget_exhausted`).

`differential_pairs` (`net_pad_groups` `[[P pads], [N pads]]` with two pads each,
`target_spacing_mm`, `max_skew_mm`, `escape_radius_mm`, `minimum_track_width_mm`) negotiate with the
batch's nets: each pair is one unit, both lanes rerouted together, its own unlocked copper
replaced. Its report is one entry of `routes`; a pair that does not route leaves both lanes in
`unrouted_connections`. Pairs count two nets each toward the pilot gate.

Pre-existing copper is removable only through `ripup_object_ids` (track/via ids of the selected
nets) or `ripup_nets`. A rip-up of pre-existing copper can reject ids the connectivity tools /
pre-save graph still report: the graph is built from the in-memory board, while KiCad merges
overlapping duplicate tracks at board save. When the planner refuses such ids, remove through
`apply_pcb_workspace_patch` (`remove_track` / `remove_via`), which resolves against the current
disk board. Workspace apply commits removals and all new copper as one patch and then saves
connectivity evidence for every selected pad group.

A successful route also reports how hard it had to work: `metrics.expansion_ratio` is expansions
against the budget, and `metrics.detour_ratio` is routed length against the straight-line lower
bound. Both are free strain signals — a connection close to its budget or far past its lower bound
is the one to look at first, regardless of what the style metrics say.

## Why a route failed

`failure_kind` says whether the search proved anything.

- `geometry` — the reachable space was exhausted **on the current `grid_mm` lattice**. This is a
  verdict about the lattice, not about continuous geometry: a fine-pitch pad escape that reports
  `geometry` at `grid_mm=0.1` can route unchanged at 0.05 (measured: 7 connections in a 0.5 mm
  pitch USB-C array, 0.2 mm track, 0.2 mm clearance). Halve `grid_mm` and retry whenever the
  failing points are in a ≤0.5 mm pitch escape and `grid_mm > pitch/4`, before reading the
  blockers. Where the engine emits `grid_limited: true` or `failure_kind:
  "lattice_exhausted"`, that field states the distinction directly — act on it, and read a
  remaining `geometry` from that build as a true continuous closure.
- `budget` — the search was cut off and proved nothing. Raise `search.max_expansions_per_connection`
  before touching the layout, and treat blocker attribution from that run as weak evidence, because
  the search may have stopped long before reaching the real wall.

A `geometry_source_envelope` seal is directional, and so is its fix. A sealed window **parallel to
the pin row** (between two same-pitch pads) is genuinely width-bound on that layer — it needs a
layer change + via (a B.Cu trunk). A sealed **perpendicular/outward** escape (the pad's exit into
open space) is not width-bound: the full track fits outward. And a "no legal path at any width" on
layer L whose channel is held by foreign nets that can route elsewhere is a **layer-channel
handoff** problem (route the channel-critical net first, or rip and re-route the foreign nets on the
freed layer), not a geometry verdict. These are the escape-direction rule and the B.Cu-trunk pattern
in `skills/pcb-routing/SKILL.md` (rule 1 / Workflow step 4, operating rule 14).

One proven-closed connection dominates a whole negotiation's verdict, because raising a budget
cannot open a geometrically closed connection. A negotiation whose failures were *all*
budget-shaped reports `layout_feedback.required=false`: it has not earned the conclusion that
anything must move.

Failure also names the obstacles it hit. Each open connection's `failure_evidence.blockers` lists
the board objects on the straight line between its pads that a track of the routed width breaks a
rule against, on each requested layer either pad is on (at most 8): `{kind: <violated rule>, against: {kind,
object_id, net, net_name}}`. The compact `unrouted_connections[]` carries them as `blockers`
(`alias`, object `kind`, `violation`) with `blocker_count`. The object decides the repair:

- a `track` / `via` with an `alias`: copper on **your** board. Pass the alias to
  `ripup_object_ids` and re-negotiate.
- a `pad`, `keepout`, `board_edge` or `board_cutout`: no rip-up can move it; escalate to
  local/joint displacement of the footprint that owns the pad.
- a `track` / `via` with no `alias`: copper this run placed for another net. It is not on the
  board, so never hand it to a rip-up. Reorder or re-plan instead.

The list is a straight-line probe, not the search's wall: an empty `blockers` on a `geometry`
failure means the direct line is clear and the search was closed elsewhere — render it.

## Partial commit

Set `partial_ok=true` to keep the connections that did route when the run fails. The plan's
`success` stays false — the board is not routed. Applying it (a `plan_id` replay uses the flag the
plan was solved with) commits exactly the routed operations and their rip-up as one patch and returns
`success: true` for that transaction with `complete: false`, the open connections in `remaining` and
`detail.completion_gate`; read those rather than `success`. An incomplete plan solved without
`partial_ok`, or one that routes no connection, is refused with `plan_not_applicable` and a
`reason` (`partial_ok_required` / `nothing_routed`), and writes nothing. The patch manifest records
`unrouted_connections`, so a later session reads what is open instead of inferring it from the
copper that happens to be present.

Keeping a spanning-tree edge is safe because same-net copper is excluded from that net's own
obstacle set: a kept edge cannot close a sibling edge. What it does fix is the **topology**, since
the kept edge pins its intermediate terminals. A later repair may therefore legitimately rip up a
same-net edge to re-choose that topology, and doing so costs nothing — only cross-net rip-up has a
price.

At the negotiated level the salvage runs once, after negotiation has already failed, in the last
order it reached. It is deliberately outside the negotiation loop: the loop's job is to find a
*complete* candidate, and letting it settle for partial results would stop it trying harder.

## Routing-feedback displacement

Local displacement consumes that feedback, freezes locked/anchored footprints, and searches only
inside the declared trust region. With no board outline it still checks exact footprint/courtyard/
Fab/pad-envelope collisions, footprint keepouts, and semantic relative constraints; only board
containment and edge-access are deferred. Moving a footprint requires exact-UUID removal of all
existing track/via copper on every incident net and complete caller-supplied ordinary pad groups for
those nets. The workspace tool plans the move and reroute on scratch, then commits removals, move,
and new copper as one patch with connectivity evidence.

A compiled profile's `repair_strategy` tier prices each candidate's collateral: `displacement_penalty`
against travel distance and `preserve_good_routes` against the routed length the move destroys,
reported per candidate as `ripped_copper_mm` and `repair_cost`. That price is the **third** tier of
the selection key, under routability and placement legality — it never lets a worse-routing candidate
win, it only decides between candidates that tie on both. With no profile the tier is flat and the
ordering is unchanged.

`plan_pcb_placement_repair_loop` runs that single step to convergence: it replans against fresh
routability feedback each round, escalates from one footprint to the blocking cluster's joint
displacement when a single move stops improving, and stops on `routable`, `no_improvement`,
`no_improving_candidate`, `cycle_detected` or the round budget. It returns the *best* round's
snapshot, not the last one, expressed against your input board as final poses plus the
incident-copper closure computed on the original graph, then reroutes the incident nets (`reroute`
options), so the plan replays as one transaction. `repair_pcb_workspace_placement_loop(plan_id)`
replays it and commits one patch with connectivity evidence. The planner never modifies the board
you pass in.

The loop carries memory between rounds, reported in `memory`: accumulated congestion fed back into
each round's scoring, an `abandoned_footprint_ids` list of footprints a round moved without
improving (later rounds stop proposing them), and a visited-placement set. `cycle_detected` means the
loop reproduced a placement it had already visited — the next round would replay the previous one,
so placement is not the lever and re-running it will not help.

## Shape: octilinear output and the style gate

Every emitted track runs at 0, 45, 90 or 135 degrees. The A\* action set is octilinear,
`pull_tight` refuses a shortcut that would leave the lattice, and `enforce_octilinear` rewrites the
stitch from an off-lattice pad centre into a 45° leg plus an axis leg. Check
`metrics.non_octilinear_segments` on a routing receipt and `routing_style_gate` on
`evaluate_pcb_route_quality`; a non-zero count means a pad escape had no legal octilinear link, a
placement or clearance problem (enforcement exists because the jog pull once shipped 35 of 71
segments at arbitrary angles). `right_angle_bend` is raised at `must` / `blocking`, and any `must`
reason sets `routing_style_gate.status="fail"`: a surviving right angle means the chamfer could not
clear, so repair it or record a deliberate human acceptance.

Every ordinary planner (signal, net and negotiated) applies the same corner definition to its own
result. After the post-route passes it bevels every remaining 90° corner between two plan tracks,
whatever their widths (an escape-neck or declared fixed stub meeting its route included;
`metrics.corner_chamfers`), and stamps `routing_style_gate` on the plan. A corner that still
survives fails the plan (`success: false`, `failure_kind: "routing_style"`, corners in
`routing_style_gate.right_angles`) and the apply refuses it (`reason: "routing_style_gate_failed"`),
unless `right_angle_policy` is `strict` or the call set `allow_diagonal=false`.

## Style profiles and route quality

`pcb_routing_style_registry` publishes every executable routing factor: its tier, type, default,
bounds or choices, unit, normalization, risk and the review reasons it maps to. Read it before
writing a profile — it is the authoritative list of what a profile may say.

A `style_profile.v1` document carries `profile_id`, `version`, a non-empty `source` and a sparse
`factors` map. `compile_pcb_style_profile` validates it and returns four separated tiers:

- `local_routing_cost` — per-step A* terms (length, via, 45/90-degree turns, clearance margin,
  board-edge margin, parallel-run proximity, layer direction, corridor deviation, history).
- `search_action` — action-set switches (`allow_via`, `allow_diagonal`, `max_via_count`,
  `front_layer_direction`, `back_layer_direction`). These change the action set or a search-state
  dimension, not the cost of an action.
- `board_review_metric` — weights that rank complete candidates; they never enter A*.
- `repair_strategy` — bounds and prices for the placement/rip-up loop.

Compilation fails closed on an unregistered factor, an out-of-range value, a wrong type, a missing
profile identity or source, and on any attempt to set a hard constraint (clearance, track width, via
geometry, keepout, locked state, layer count, DRC severity, waivers). Omitted factors take their
registered default. The routing engine prices by routing role (each net's role plus the project's
`kicad_auto.routing_cost`), not by a style profile: `plan_pcb_negotiated_routes` and the placement
planners validate a profile they are given, the review reads it, and the router takes only
`allow_vias` and `search.allow_diagonal` from the caller. Track width, clearance, via geometry
(`rules`), grid and budgets (`search`) stay explicit caller arguments.

`evaluate_pcb_route_quality` scores routed copper into `pcb_route_quality.v1`: length, vias, bends by
angle, right-angle count, sub-threshold fragments, parallel foreign-net runs, layer-direction
conflict length and nets detouring past their own straight-line lower bound. Every review reason
carries `maps_to`, naming the registered factors that can act on it. The score ranks candidates only
— all items are `non_blocking` and none participate in a gate.

`per_net` attributes every board-level finding back to the net that owns it, with **untruncated**
object IDs per finding kind, and adds a bounded `confidence` with an itemised
`confidence_deductions` map and a `confidence_band` of `high`/`medium`/`low`. The confidence is a
triage heuristic over routed geometry — which connection deserves a look first — not a probability
and not a correctness verdict; correctness stays with geometry and DRC. Because every deduction is
reported separately, a band is always explainable rather than an opaque score. The `low_route_confidence`
roll-up reason inherits the registered factors behind the deductions that actually fired, so it stays
as actionable as every other reason.

The parallel-run count is a proximity proxy, not a coupling model. Two refinements bound it:
identified differential pairs are exempted by default (their two polarities are foreign nets running
deliberately close, so without the exemption every routed pair is a guaranteed false positive), and
`parallel_criterion="stackup_relative"` replaces the fixed millimetre window with one scaled by the
board's own dielectric heights where the `setup` stackup declares them. The response reports
`parallel_criterion.stackup_status`, the per-layer windows it could derive, and
`differential_pairs.removed_parallel_finding_count`. A board with no stackup falls back to the fixed
window and says so; nothing is inferred to fill the gap. Pass `differential_pairs` to state the
exempt net-code pairs yourself, or `exempt_differential_pairs=false` to see the raw geometry.

### Declaring a pair for review

`declared_pairs` takes one entry per pair as `{"nets": [...], "profile": {...}}`. The profile needs
`schema_version`, `profile_id`, `kind`, a non-empty `evidence_refs`, `coupling`, and for a pair review
`max_skew_mm`, `target_spacing_mm` and `spacing_tolerance_mm`. A bare `{kind, target_spacing_mm}`
fails schema and then produces a misleading `gap_deviation` finding.

```json
{"declared_pairs": [{
  "nets": ["/usb_p", "/usb_m"],
  "profile": {
    "schema_version": "special_routing_profile.v1", "profile_id": "dp-usb",
    "kind": "differential_pair", "coupling": "continuous",
    "evidence_refs": [{"source": "datasheet", "ref": "sha256:<evidence-hash>",
                       "note": "USB 2.0 pair: 90 ohm nominal"}],
    "max_skew_mm": 0.5, "target_spacing_mm": 0.4, "spacing_tolerance_mm": 0.05}}]}
```

`target_spacing_mm` is centre-to-centre (width + gap). For an ordinary-routed pair the blocking
criterion is length skew (`max_skew_mm` / `geometry.length_mismatch_mm`); a polarity mismatch
> 5 mm is a blocking review finding.

A v2 profile's `pair_nodes` bound the measured pair: each polarity is measured along its shortest
copper path through its node pads, so a branch to another pad (a termination resistor on one
polarity) adds neither length, vias nor an uncoupled span. Without `pair_nodes` the whole net is
measured.

### The pair evaluator

`evaluate_pcb_differential_pairs` reviews each pair on its own and emits `pcb_diff_pair_quality.v1`;
its compact default keeps only bounded pair metrics and an artifact reference, while full review
items remain in the artifact. A successful special-route apply already embeds this same compact
quality verdict, so do not repeat the evaluator after that apply unless the verdict is unknown or
blocked. The evaluator reports:
per-polarity routed length, absolute and relative skew, coupled versus uncoupled length with the
longest single uncoupled span, gap min/max/mean/stddev along the coupled run with the deviation from
a known target (`gap_mm.target_mm` is the copper gap, `gap_mm.centerline_target_mm` the centre-to-centre
pitch; a profile's `target_spacing_mm` is the pitch, a `.kicad_dru` gap or netclass `diff_pair_gap` the
gap, and the other one follows from the routed trace width `gap_mm.trace_width_mm`), and symmetry (per-polarity via count, layer sequence, bend count). Identification is
tiered and the tier is in every record — `declared` (a `special_routing_profile.v1`/`.v2` you pass in, or a
`.kicad_dru` rule naming the nets), `netclass` (a shared `.kicad_pro` class defining
`diff_pair_gap`/`diff_pair_width`), or `name_convention` (KiCad's own case-sensitive suffix rule,
minus a documented power/plane exclusion so `VIN+`/`VIN-` is not read as a pair). That suffix rule
is case-sensitive `+`/`-` and `P`/`N` and nothing else, so a board naming its pairs `/usb_m` +
`/usb_p` identifies **no** pair and measures nothing while still returning success; those
candidates come back in `identification.near_miss_suffix_pairs` with a `near_miss_hint` when
nothing at all was identified, and `declared_pairs` is the only way to measure them. Only a tolerance
from a declared source can raise a `must`; where a `.kicad_dru` rule already covers an aspect, KiCad
DRC owns that gate and the item says so. Arc copper, zone copper and half-routed pairs come back as
`unknown` with a reason, never as a pass. When a pair was routed as ordinary signals, declaring a
`spacing_tolerance_mm` will surface a `gap_deviation` finding that is an artifact of the
declaration, not a coupling defect — the ordinary router never held the polarities at
`target_spacing_mm`. With `coupled_regions`/`escape_regions` declared, the evaluator enforces the
target band only in the coupled region and exempts the escape region.

## Acid angles

`evaluate_pcb_acid_angles` checks pads whose directly attached tracks form a bad junction: two tracks
leaving the same pad must meet at 45° or 135°, never 90°, never an acute V. By default it reports
only the fabrication acute-V band `[5, 43]`; add `[75, 105]` explicitly to review the right-angle
house rule. Mid-run 45°/135° branches are never reported. Per violation:

- `severity` — `high` = acute V (worst); `medium` = requested right-angle deviation;
- `lever` — `routing` (a 45° re-escape corridor is clear) or `displacement` (sealed by the pad's own
  or a neighbour's envelope);
- `violating_pairs[]` — the two tracks as compact `track:<net>:<layer>:<x1>,<y1>-><x2>,<y2>` aliases
  with geometry and the junction angle;
- `local_geometry_screenshot` — one crop per violation, labelled with refs, pad alias and net.

Decide each, in order: (1) routing lever → rip one track by alias and re-route it as a short single
stub out of the pad with the branch 45°/135° off-pad; (2) displacement lever → re-route from another
same-net pad if the pad need not be the hub, and only then hand the violation to `$pcb-displacement`;
(3) when both tracks are individually best and restructuring would destroy working copper,
accept and record it as a known deviation. Each repair is a normal hash-bound transaction. Run the
scan after open connections are repaired: an unconnected pad is worse than a bad angle.

## Copper under connectors

`evaluate_pcb_route_quality` always returns `connector_underbody` (`pcb_connector_underbody.v1`).
It runs only over the references the bound `component_roles.v1` calls `connector`; without bound
records its `evidence` is `status: "unavailable"` with `reason_code: "input_missing"`; otherwise it
is `verified` (no finding) or `rejected` (findings), and the response's `validation` lists it as an
advisory check that never decides the verdict. The body is the F.Fab outline, else the silk outline, else the
courtyard. Every finding is `severity: "should"` and leaves the gate alone:

- `component_side_copper_under_connector` (`net`, `layer`, `own_net`, `length_mm`, `tracks`):
  another net's track on the connector's own side under its body; the connector's own nets only
  when it has SMD pads, and only beyond the SMD pad field plus 0.25 mm (behind the USB-C rows,
  under the shell). Through-hole pins leaving under their housing are not reported.
- `untented_via_under_connector` (`via`, `mask_side`): mask open on the connector's side, by
  board setup `tenting` or the via's own override.
- `pair_under_connector`: a pair net (the `differential_pairs` argument or the workspace's
  declared pairs) that does not end on this connector, under its body on any layer.

Keepout areas in the footprint are enforced by the router and DRC. Runs under 0.1 mm are pad
exits and are dropped; arc tracks are not sampled.

## Footprint wraps

`evaluate_pcb_route_quality` appends `footprint_wraps` (`pcb_footprint_wrap.v1`) unless
`include_footprint_wraps=false`; a compact response keeps the top five. A wrap is footprint F ×
net N where N's track runs at clearance from F's pad hull (within `w/2 + clamp(w, 0.1, 0.25)` mm,
parallel within 30°) over ≥ 1/3 of the hull's clearance ring, and that stretch turns ≥ 85°. Pad
entries and tracks touching F's own pads never count; a straight run along one side never
qualifies. It is informative (`participates_in_gate: false`) and every wrap carries
`requires_agent_decision: true`. Per wrap:

- `coverage`, `normal_span_deg`, `layer`, `clearance_mm`;
- `connected_pads` — F's pads on N (empty: N only passes by);
- `hugging_tracks` — compact track aliases, usable directly as `remove_track` targets;
- `region_mm` — pass to `render_pcb_region` / `read_pcb_region_slice`;
- `rotation_evidence` (2-pad parts) — nearest-pad airwires now vs. after a 180° turn:
  `airwire_conflicts` (crossings, or an airwire passing over the part's other pad) and
  `nearest_airwire_sum_mm`; `rotate_180_helps` when it uncrosses, or shortens without adding a
  conflict;
- `suggested_levers` — ordered from `rotate_footprint`, `move_neighbors`, `reroute`, `accept`;
- `rip_tracks` / `reconnect` — the copper to remove before re-posing F and the pad sets to route
  afterwards: for N and every net on F's pads, the tracks on that layer reachable from F's pads
  (and the hugging tracks) through connected copper, stopping at another footprint's pad or a
  via (a remnant lying inside that stop pad goes too). `reconnect[].vias` names via ends.

Decide each after looking at the region: (1) rotate the part (`place_footprint` with the new
absolute `rotation_deg`) when the evidence says it helps; (2) otherwise move one to three
neighbours through `$pcb-displacement`; (3) remove exactly `rip_tracks` (one `remove_track` per
alias) before the pose change, since rotating or moving F detaches every track on its pads; then
route each `reconnect` pad set (`plan_pcb_multi_pad_route` → `route_pcb_workspace_net`), and
reconnect any listed via end.
The rip set covers re-posing F only; a neighbour moved in (2) detaches its own tracks. Keep the
result only when the scoped length and via count are not worse, DRC and connectivity stay
clean, and the wrap is gone; otherwise restore the checkpoint and record the wrap as accepted
with the reason.

## Zones and routing order

Plane-role inner-layer zones are created right after placement (SKILL.md copper order, line 1);
outer pours and the final refill come after routing (line 6). A zone is a derived mutation, not an
input to ordinary global/detailed routing: it is visible to the router only when
`zones_block=true`. Zone fill
requires a discoverable KiCad Python/pcbnew provider and uses `ZONE_FILLER`; it is not simulated by
writing `filled_polygon` expressions. Re-run DRC after fill; do not build default pre-fill, island,
neck, thermal, or return-path optimization loops.

`update_pcb_workspace_zone` names its zone as `zone:<net>:<layer>:<i>`, where `i` counts the
same-net, same-layer zones from 1 in object-id order: the only GND pour on B.Cu is
`zone:GND:B.Cu:1`, never `:0`. `read_pcb_generation_graph_slice(kinds=["zones"],
projection="zone_ref_compact")` lists them.

`create_pcb_workspace_zones` and `update_pcb_workspace_zone` derive the default zone outline from
line-defined Edge.Cuts bounds. On a preboard candidate — no Edge.Cuts yet, or a malformed or partial
existing outline — an explicit `outline` is required on every zone create/update, or the call errors
with "a zone outline was omitted and the board has no line-defined Edge.Cuts bounds".

`create_pcb_workspace_zones` pours several nets in one mutation: one zone per net, each with its own
`pad_connection` mode, and same-layer outlines must not overlap with positive area (shared edges are
legal — adjacent zones are how per-region solid/thermal is expressed, since a zone carries exactly
one net and one mode). Several non-overlapping zones of the **same** net on one layer are allowed,
e.g. an F.Cu GND pour split into pieces around a MIPI corridor; any positive-area overlap errors. `pad_connection="auto"` resolves to a concrete mode before any zone op is
built: through-hole pads thermal, small or clustered SMD pads solid, large/isolated SMD pads thermal,
and the exact `{SMD -> solid, THT -> thermal}` split becomes `thru_hole_only`; the per-pad
classification and `matches` flag are returned as `auto_evidence`.

**Keep a GND zone's `pad_connection` consistent across F.Cu and B.Cu, and prefer `thermal`.** A
`thru_hole_only` F.Cu pour around a fine-pitch THT connector (e.g. J1) is a fragmentation risk: the
solid-flooded SMD pads and spoke-relieved THT pins can split the pour into disconnected islands that
DRC then reports as "Zone GND F.Cu ↔ Zone GND F.Cu" unconnected. `thermal` on both layers reliefs
SMD and THT alike, keeping the pour one connected polygon. **If a GND pour fragments into multiple
disconnected filled polygons, that is a red flag** (a `zone_fragment` open, located in
`zone_fragments`; "Connectivity verdicts are cross-checked against DRC") — resolve it by the `pad_connection` /
`min_thickness_mm` choice, and if stitching vias are still required, place them **off-pad, never
in-pad**: the router's `via_in_pad_policy:forbid` only governs during search, not patch-apply.

A fill is bound to the board state at the moment it ran, not to the zone. Any track or via added
afterwards leaves the filled polygon stale, so every copper change needs one
`update_pcb_workspace_zone(refill=true)` (or a `fill_zones` op) — **one refill per checkpoint,
never one call per layer**. KiCad's native zone filler re-zones the whole board, so the
one-call-per-zone habit is pure waste (`measured-evidence.md` §E13). The receipt's `detail.zone_fill.zones[]` carries a `filled_polygon_sha256` for **every**
zone on the board: read the untouched layer's hashes here and compare them against the previous
fill's. Equal hashes prove that pour serialized identically (a track/via on `F.Cu` cannot change
the `B.Cu` pour); a difference means the mutation did affect it and the recompute is the correct
result. The proof is read from the one refill's hashes — it is never produced by re-filling the
untouched layer a second time.

Routing-batch applies still run DRC while that filled polygon is stale. Their delta is
`drc_phase="intermediate"`: only clearance or unconnected findings that cite a copper-zone UUID are
deferred until refill, while every non-zone finding remains blocking. A `fill_zones` mutation
produces `drc_phase="final"`; its DRC is unfiltered and must not carry deferred zone findings.

`analyze_pcb_postfill` reports persisted filled-polygon membership, islands, neck estimates and
sampled return-path evidence. Those are deterministic sampled/section estimates, not field solving,
thermal simulation, or fabrication sign-off. An island is a filled polygon with no same-net pad,
via or track contact. It takes `response_profile` (`compact` default).

`plan_pcb_stitching_vias` is the geometric post-processing pass that turns a filled GND pour into
a stitched one; `stitch_pcb_workspace_vias(plan_id)` replays its plan. It grid-scatters through-vias at λ/20–λ/10 spacing (from
`max_concern_frequency_hz`, or `spacing_mm`; absent frequency defaults to 2.4 GHz → ~4.3 mm), filters
each site against pads / foreign-net copper / via-via drill spacing / drill holes / keepouts, then
adds the priority passes: a GND via within `pattern.signal_layer_change_vias_proximity_mm` (1 mm)
of each foreign-net layer-change via, a board-edge ring inset by `pattern.edge_ring_margin_mm`, and
via fences around `priority_footprint_refs` (the connectors / oscillators / regulators the
component role records name; nothing guesses them). The plan reports per-region counts and
the spacing estimate and ends with a `fill_zones` op; the apply previews by default (`dry_run=true`),
and a real apply refills and runs DRC in the same patch, because adding a via invalidates the pour. The antenna
keepout has no board primitive: pass it as `keepout_polygons_mm` (board-space polygons) or rely on
`forbid.vias`/`forbid.copperpour` keepout objects. Sites are always off-pad — `via_in_pad_policy:forbid`
is baked into the planner, not just the search.

## Current unsupported boundary

- Arc tracks and analytic exact curved geometry: curves use deterministic bounded polygonization,
  and Edge.Cuts arcs are conservatively sampled with their chord-error bound added to routing
  margin. Arc connectivity is evaluated separately from straight-track connectivity.
- Special-net APIs create and post-validate evidence-bound candidates. Automatic meander synthesis
  and field-solver impedance proof remain outside the router.
- Blocker attribution covers obstacle geometry the router indexes; a probe it cannot attribute is
  counted, never dropped.
- Post-fill neck and return-path results are deterministic sampled/section estimates, not field
  solving, thermal simulation, or fabrication sign-off.
- Only registered factors are executable. A new cost term, action or heuristic needs a registry
  version bump with tests and benchmarks; proposing one in prose grants it no execution path.
- A style profile applies to the whole board. Per-netclass factor overrides are not implemented.
