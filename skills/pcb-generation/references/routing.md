# Routing: the copper stage

Read this when the workflow reaches copper (SKILL step 5) or a routing failure needs repair. It
covers everything that draws, removes, diagnoses or evaluates tracks, vias and zones on a placed
candidate, and the one repair copper drives: moving a footprint *because* a route failed, together
with the reroute of its incident nets in the same transaction.

## Plan arguments

The plan/apply contract is SKILL routing rule 5. Routing, stitching and fan-out applies always
run DRC and, for routing, the connectivity check on a staged copy; neither can be turned off.
Planners nest rarely tuned knobs: hard rule
overrides in `rules`, solver grids and budgets in `search` (the net order is the top-level
`route_order`), fine-pitch levers in `escape`,
the via keepout in `high_speed_keepout`, and a repair's reroute in `reroute`. A bare knob name below
means that field; the tool's published schema shows where it lives.

## References (read the section when the step needs it)

- `routing-tool-semantics.md` — cross-tool semantics, by section: routing parameters and
  topology, special pairs and impedance, hard constraints, net naming and route order, apply
  outcomes and the DRC gate, copper modes, pin-access and thermal-spoke reservation, local
  clearance rules, via tiers, netclass rules, plane fan-out, connectivity truth, congestion
  diagnosis, global and negotiated routing, partial commit, displacement repair, shape, style and
  quality, pair review, acid angles, connectors, footprint wraps, zones, unsupported boundary.
- `concurrency.md` — the pilot pass (step 3), the dispatch block every routing worker prompt
  carries, and the mandatory return set.
- Schemas under `../../../docs/contracts/pcb-generation/schemas/` when interpreting a routing artifact:
  `pcb_layout_feedback.v1`, `pcb_route_quality.v1`, `pcb_diff_pair_quality.v1`,
  `pcb_local_displacement_plan.v1`, `pcb_joint_displacement_plan.v1`,
  `pcb_placement_repair_loop.v1`, `style_profile.v1`, `special_routing_profile.v1`, `.v2`.

## Before the first copper

Classify every selected net per routing rule 3; handing a net to the wrong path is a scope error.

- **Power closure.** Classify every rail through `power_tree.v1`; a net name or nominal voltage does
  not supply a current. For each track or mixed rail require continuous current, worst-case length,
  maximum drop, allowed temperature rise, current basis and evidence. Create the plane zones in
  copper-order step 1 before planning power distribution. Any zone change stales the plan. Run
  `plan_pcb_power_distribution` and apply its `plan.plan_id` with
  `apply_pcb_power_distribution_rules` (`dry_run=false`); add margin only through the planner's
  `width_overrides_mm`, never by editing the distribution. Choose each rail's current basis by
  `tool-semantics.md` "Power distribution" and record it in the workspace.
- **Board Setup rules.** Board-edge clearance (`min_copper_edge_clearance`) and netclass clearance
  are resolved by the tools and can only be tightened by arguments; a style profile never carries
  them. A netclass clearance above a footprint's own pad gap produces DRC errors no layout move can
  clear (`footprint_intrinsic_pad_gaps` in the workspace DRC summary). Resolve it as a confirmed
  footprint-local clearance equal to the measured gap with the patch op `add_local_clearance_rule`
  scoped to the two pads' nets (`scope: {nets: [...]}`; refused below the project minimum with
  `local_clearance_below_fab_floor`) — never by relaxing
  the whole netclass and never as routing debt. A netclass below the board floors (e.g. an imported
  reference design's via under `min_via_annular_width`) or without the stackup's pair geometry is
  corrected before routing, after confirmation, with the patch op `set_netclass_fields`
  (`tool-semantics.md` "Netclass rules"), never a hand edit of the `.kicad_pro`.

## Copper order (quick path)

Each line is one or more plan→apply rounds; every apply passes `dry_run=false` and is checked for
`applied: true`.

1. Plane zones on the plane-role inner layers, created right after placement (`zones_block=false`).
   The zone net is what tells a GND plane from a power plane. A rail's source pad (a supply
   connector pin, a regulator output) that reaches its plane only by thermal spokes carries a
   fraction of the rail: set it `solid` with the workspace op `set_pad_zone_connection`, then
   `fill_zones` (pcb-review `pcb.power.entry_current`; rec11's J1.1 had 1.2 mm of spokes, ~0.75 A).
2. Differential pairs, one special plan→apply at a time: a special plan binds the exact board, so
   any other apply stales it; re-plan it.
3. Run `kicad-auto-mcp route-copper WORKSPACE` to plan and apply fan-out per deferred rail with
   actual `fanout_layers`, including imported stacks with signal-typed layers. Each plan binds
   the filled candidate left by the preceding apply. Fan-out repeats while KiCad measures fewer
   opens on a rail. When the ordinary batch is next, pass
   `--signals ordinary.json` with its negotiated-planner arguments to run it after fan-out and
   refill the candidate and revisit pours the new copper left disconnected. Otherwise run the
   intervening power stage first. The command reports
   before/after KiCad opens by net and for the board, including zone fragments. Pass
   `high_speed_keepout` (`nets`: pair nets, globs allowed) in the ordinary request or the
   shared `--fanout options.json`, and on later routing plans.
   If the short stubs fail, the plane planner tries a bounded single-layer octilinear path
   to a legal via site at the requested width and reach. Once the pour is filled, new vias
   must reach its main connected copper, and reused vias must also span the pad layer. Read `blocked_by` on an unserved pad.
   A search deadline or expansion budget leaves the geometry undecided. Inspect `degraded` stubs.
   For an ordinary batch with `partial_ok: true`, `--signal-passes N` allows up to N passes
   at the supplied per-pass budget. After a committed pass, KiCad refills the pours. Further
   passes continue only while total opens decrease and the requested nets have remaining opens.
   They preserve existing copper, scoped pad groups and bus/source declarations. Replacements
   and explicit rip-up apply only on the first pass.
4. Track-carried power rails (`power_track`, netclass applied first). Read `topology_resolution`.
   Route small local nets around small parts (oscillator, LDO EN, level shifter) before a many-pad
   rail that passes them.
5. Signals in negotiated batches as large as the time ceiling allows (default `time_budget_ms`
   100000). Pin-access reservation keeps every unconnected pad an escape corridor and thermal-spoke
   reservation keeps the minimum spokes of other nets' thermal pads; DRC after the fill judges
   `starved_thermal`. A starved pad has no room for the spokes, so no thermal dimension fixes it:
   set that one pad `solid` with `set_pad_zone_connection`, then `fill_zones` (the finding's
   `repair_hint` names the pads). A fine-pitch pin the pour cannot reach at all first needs
   `add_local_clearance_rule` with `scope: {net: <zone net>, items: zone}`.
6. Outer GND pours, `plan_pcb_stitching_vias` → `stitch_pcb_workspace_vias`, one refill, final DRC.
   The layer-change pass serves the L1 reference-plane transition targets.

Routing is incremental by default (`copper_mode="incremental"`): existing same-net copper stays and
only missing connections are routed. Locking is a rare designer-fixture tool, not a routine step.
For a connector pin field too narrow for the rail width, prefer `add_local_clearance_rule` scoped
to the rail (`scope: {nets: [<rail>]}`) over hand stubs or neckdown.

## The four rules that define copper

### 1. A failed route says *why* it failed, and the reason picks the repair

Never escalate on "the route failed". Read `failure_kind` first:

- **`budget`** — the search was cut off and proved nothing. Raise `search.max_expansions_per_connection`
  and retry. A run whose failures were all budget-shaped reports `layout_feedback.required=false`,
  and its blocker attribution is weak: the search may have stopped before reaching the real wall.
- **`geometry`** — the search exhausted the reachable space **on the current `grid_mm` lattice**,
  not in continuous geometry: a fine-pitch escape whose legal centreline window contains no lattice
  point reports `geometry` and routes untouched one grid refinement later. Refine the grid (rule 2
  step 1) before treating it as closed.
- **`enclosure`** — names `enclosed_pad` and `enclosing_net` (step 3 "Enclosures").

Then read the **classification gate**, `layout_feedback.placement_variable` of the coarse plan
(`plan_pcb_global_routes`):

| `placement_variable` | Meaning | Displacement loop |
|---|---|---|
| `true` | A footprint's pads or keep-out bound at least one `blocking_clusters` entry — a congested gap whose `references` name the footprints forming it; moving one can widen it. | The ladder may feed it into a bounded displacement round (`plan_pcb_local_displacement` / `plan_pcb_placement_repair_loop`), which tries the cluster footprints first. |
| `false` | No congested gap is bounded by a footprint: board copper, board keep-outs or the edge close every cluster, or nothing overflows. | No footprint move widens a channel; stop at grid refinement / rip-up unless `pad_escape_deficits` name a pad. |

The placement stage (`validate_pcb_placement` → `fanout_feasibility` `classification`) is the
stronger evidence for `placement_variable=false`. The coarse plan is an estimate: a cluster names
what bounds a gap, not a proof that the detailed router fails there.

**Escape direction.** A `geometry_source_envelope` verdict means no footprint move can fix it; it
does not mean the connection is unsolvable. Run `explain_pcb_connection_spatial_context` and orient
the sealed window against the pin row:

- **Parallel to the pin row** — the window between two same-pitch pads is width-bound **on that
  layer**. The fix is a layer change + via (a B.Cu trunk), possibly after handing the channel off
  from foreign nets that hold it (routing rule 14).
- **Perpendicular / outward** — the pad's exit into open space is not width-bound: a 0.5 mm pad's
  outward exit carries a 0.5 mm track.

Only after (a) the full-width outward escape, (b) a necked solve, and (c) a layer/via change (plus
the rule 14 handoff) may a source-envelope connection be recorded as placement-invariant open.

Then read each open connection's `blockers` (the objects on the straight line between its pads that
the routed width breaks a rule against, each with its `alias`, object `kind` and `violation`) and
choose the repair by what the object is:

| Blocker | What it is | What to do |
|---|---|---|
| `track` / `via` with an `alias` | copper already on **your** board | pass the alias to `ripup_object_ids` and re-negotiate |
| `pad`, `keepout`, `board_edge`, `board_cutout` | footprint copper or a board boundary | escalate to routing-feedback displacement of the owning footprint (the pad alias names its reference) |
| `track` / `via` with no `alias` | copper this run placed for another net | **never** hand it to a rip-up; reorder or re-plan (below) |
| `violation: "thermal_spoke"` | a reserved thermal spoke of another net's zone-connected pad | route another way, or make that pad's/zone's connection solid |

The list is a straight-line probe, not the search's wall: a failure with no `blockers` and no
enclosure record still needs a render.

**Re-planning around this run's copper.** Move the net that owns the most pads on the congested
device to the front of `route_order` so it claims the channel while it is empty. Expect the loss to
**move, not disappear**, and say so: a reorder that trades one open connection for another is a
correct outcome, not an improvement. When orders tie on `routed_connection_count`, choose by damage:
(1) leave the opening on the net with the fewest pads, (2) then fewer vias, (3) then shorter total
length. Record the criterion with the order.

### 2. Cheap repairs before expensive ones

For an automatic repair, choose the next step by its diagnosed cause. For an ordinary signal
with a concrete local route, see “Choosing local copper for ordinary signals” below.

1. **refine `grid_mm`** — for a `geometry` failure in a pad escape of **≤0.5 mm pitch** with
   `grid_mm > pitch/4`. Halve it and retry on the failing nets only (two-stage grid, step 3). It
   costs solve time only and stays available on a fixed-placement input. The blockers will not
   suggest it: a lattice-exhausted escape names the connector's own neighbouring pads, which reads
   as a displacement case.
2. **more budget** — for `failure_kind="budget"` only;
3. **reorder / re-negotiate** — the negotiator raises history cost but keeps the order, so a
   different `route_order` is the caller's lever;
4. **rip up copper** — a `track` / `via` blocker with an alias, exact ids, no footprint moves;
5. **move a footprint** — `plan_pcb_local_displacement`, then joint displacement, then
   `plan_pcb_placement_repair_loop`.

When step 1 is exhausted and the failure persists, the first move is a diagnosis:
`report_pcb_congestion_region` (routing rule 14), before steps 4–5 and before any `blocked`
declaration.

**Loss conservation between steps 3 and 4.** When genuinely different orders converge on the same
`routed_connection_count`, differing only in which connection is open, the board has hit a
channel-capacity ceiling; two convergent orders are enough evidence. The question becomes "which
segment loses" (rule 1 criteria). Steps 4–5 change capacity, so reach for them only knowing they
must raise the ceiling.

Step 5 destroys **all** copper on **every** net incident to the moved footprint and rebuilds it in
the same transaction. A `style_profile.v1` `repair_strategy` tier prices that trade only as a
tie-break under routability and placement legality.

**The ladder terminates when the next step is forbidden.** Record at scope binding whether
displacement is permitted: a locked or anchored footprint, a caller instruction, or a README/handoff
naming placement as fixed makes step 5 unavailable. A routing test template is **not** automatically
fixed-placement; read its README / ROUTING-BRIEF (some state that footprint poses are run variables
and leave every footprint `locked: false`). Before a `blocked` report, confirm step 1 was taken; loop
back to it once, never to steps 2–3. When the repair the blockers point to is the forbidden one,
report `blocked` with the connection, `failure_kind`, the footprints owning the named pad blockers,
the invariant that forbids moving them, and the finest `grid_mm` tried. Reopening placement is
`needs_user`.

**On a movable input, a `blocked` report must prove the ladder was walked:** run a read-only
`plan_pcb_local_displacement` or `plan_pcb_placement_repair_loop` first and record its result.

Same-net copper is **free**: it is excluded from its own net's obstacle set, so ripping a sibling
edge of the same net to re-choose its topology costs nothing. Cross-net rip-up has a price.

### 3. Style is bounded and registered; hard rules are arguments

A `style_profile.v1` carries only registered, bounded factors. It can never relax clearance, track
width, via geometry, keepouts, locked state, layer count, DRC severity or a waiver; compilation
fails closed.

Fabrication rules are **explicit arguments** (fields of the planner's `rules`), resolved from the
project on every call:

- `edge_clearance_mm` — the tools read Board Setup `min_copper_edge_clearance` from `.kicad_pro` and
  never route below it; a smaller explicit value is rejected, a larger one tightens.
- `net_clearances_mm` — netclass clearances above the scalar resolve automatically
  (`design_rules.net_clearances`); an explicit map (keys: codes, names or globs; an unmatched name
  errors) only tightens. Two nets keep the larger of their clearances.
- `net_track_widths_mm` — per-net width (keys: codes, names or globs; an unmatched name errors).
  Every net keeps its `.kicad_pro` netclass width unless the map names it; a net in no sized class
  uses `track_width_mm`. A netclass width is a **target**, not a floor: at a fine-pitch escape it
  can neck (`necked: true`, a recorded deviation) or exit outward at full width (rule 1).
  `netclass_width >= pitch` is never a verdict that the net cannot route.
- `zones_block` — treat foreign filled copper as an obstacle. Off for a pour that re-fills around
  new tracks; on for one that must stay intact (a split plane).

If DRC reports `copper_edge_clearance` on routed copper, Board Setup changed after the plan was
solved: re-plan, do not waive.

**Routing order has a computed default** (`search.route_order_policy="auto"`, semantics in
`routing-tool-semantics.md` "Naming nets, and the order they route in"). An explicit
`route_order` wins; record why you set it.

**Leave power-pin escapes before boxing them in.** Tier 0 (pairs, clocks) routes before power, so a
pair or bus that runs past an IC's power or ground pins can wall them in. Before a pass that routes
pairs or clocks next to a power pin, check that pin has an escape left (or route its fan-out /
plane via first with an explicit `route_order` or `fanout_pcb_workspace_plane_vias`).

### 4. Route the first pass deterministically

Run the first pass with the deterministic default profile and ship that result; style is stated
through a `style_profile.v1` (step 5), never chosen by a search.

## Routing rules

1. Verify the candidate hash matches `workspace.json` before planning. A changed hash is `stale`.
2. Confirm the routing, via and zone capabilities in `pcb_generation_capabilities` before planning.
   Never hand-edit tracks or S-expressions. Hand copper is drawn only as manual copper (step 4
   "Manual copper"), after the planners refused.
3. Route only what the caller selected, each net on its own path:
   - differential, length-matched, impedance-controlled, RF and sensitive-analog nets: the special
     router (rule 4); a clock is special only when a sourced constraint exists;
   - `power_track` rails with an applied power netclass: the negotiated router, in their own batch;
   - Deferred rails with classifier `fanout_layers`: connect pads to their own pours with
     `fanout_pcb_workspace_plane_vias`. This also covers imported stacks whose copper layers
     all have the signal type;
   - everything else: the ordinary routers.
   - A handoff match group (signal_path `match_group`) is judged by pcb-review in time against
     the skew budget its `timing` gives; once its paths are routed, `plan_pcb_length_tuning` adds
     only what the budget still lacks, nothing for a group already inside it, and reports any path
     it cannot bring in (`short_mm`, `reason`) instead of passing it.
   - A match group of differential pairs takes `pairs` (each pair's profile and pads, as routed,
     with `layer`/`allow_vias`, and the same `clearance_mm`): the planner re-routes all of them,
     innermost first, with coupled bumps, so it also handles pairs nested in U-turns (connectors
     side by side on one edge) and pairs not yet routed. Single-ended bumps on a pair lane break
     its coupling; `no_room` on a nested inner pair is this case. Start `max_height_mm` near 4 and
     lower it while the plan still passes (taller bumps lengthen every pair outside them). A plan
     still short names the pair in `groups[].pairs[].length_tuning.short_mm`: room above the
     group is the limit (sc035hgs: R25 inside the band; with the pad strip under FPC bodies
     open, outer pairs route under the connector instead -- keep it closed with a track keepout).
4. Keep special nets on their own path. `plan_pcb_special_routes` runs only with a non-empty
   evidence-bound `special_routing_profile.v1`/`.v2`; a constraint failure returns no committable
   operations. A `differential_pair` profile routes the pair as a rigid corridor (coupling and
   equal length by construction), so the pair routes **first**. **Never hand a differential pair to
   the ordinary negotiated router** — the two polarities route independently and the skew comes
   back.
   - `target_spacing_mm` is the **centre-to-centre** pitch (width + gap), not the gap.
   - `coupling` is required: `continuous`, or `independent_fallback_allowed` only for a low-speed
     CAN/RS-485/LIN pair whose source does not require coupling. Evidence notes never decide it.
   - An impedance target's width and gap come from the fabricator's calculator for the named
     stackup, never from a generic formula (`routing-tool-semantics.md` "Impedance geometry
     comes from the fabricator").
   - **Any pad pitch outside the coupled-spacing band needs an escape region.** Compare the two
     polarity pad centres at both ends with `target_spacing_mm ± spacing_tolerance_mm`; when either
     end is outside, set `escape_radius_mm` and `minimum_track_width_mm` (equal to the track width
     for spacing-only fan-in/out, smaller for a real neckdown). Missing/illegal escape fields fail
     closed.
5. Plan, inspect, then apply that exact artifact through the workspace transaction.
   - Solve every planner against the **workspace candidate** (`workspace.json` →
     `candidate_board.path`); a plan solved against any other board is refused at apply. Apply
     and check it as SKILL rule 5 says. A replay is refused if its project design
     rules (netclasses, board design settings, `.kicad_dru`) changed after planning — for example
     after `apply_pcb_power_distribution_rules`, `set_netclass_fields` or
     `add_local_clearance_rule` — or, for special, fan-out and stitching plans, if the board
     changed at all (routing and repair plans survive while their neighbourhood holds:
     `routing-tool-semantics.md` "Plan freshness"). Plan again against the current state. Use the latest stitching plan’s
     `unserved_layer_changes` when justifying a manual return via.
   - A failed plan is `applicable: false`; applying it returns `plan_not_applicable`.
   - **Plan responses** always carry the canonical `unrouted_connections` (pad aliases, `net_name`,
     `failure_kind`); read that, not `routes` / `partial_routes`.
6. Use exact UUID-backed IDs or aliases for every rip-up. Reject missing, ambiguous, or locked
   targets, and never rip up copper the selected nets do not own.
   - A negotiated rip-up may reject UUIDs the graph still reports: KiCad merges overlapping
     duplicates at save. Do not retry the negotiated rip; remove through `apply_pcb_workspace_patch`
     (`remove_track` / `remove_via`), which resolves against the current disk board.
   - When a net's own prior copper is the blocker, remove it with the patch op `remove_net_copper`
     or route with `copper_mode="replace"`, then re-negotiate the clean net once
     (`routing-tool-semantics.md` "Copper modes and locked copper").
7. **Diagnose before escalating.** A displacement proposed without a `geometry` verdict and a named
   `displacement` blocker is a guess; moving a footprint on a budget-shaped failure destroys working
   copper for nothing.
8. A failed route returns no committable operation set unless `partial_ok=true` was requested.
   Never partially apply a failed operation set by hand.
9. `partial_ok=true` does not make a net partly connected — the net is **failed**. The apply's
   `success: true` only says the routed subset committed; `complete: false` and `remaining` say what
   is still open.
10. Do not restart broad routing to chase a cosmetic zone island, neck, thermal or inferred
    return-path preference. After fill, handle concrete DRC failures, explicit unconnected results
    and sourced special requirements only.
11. Do not integrate or fall back to Freerouting, KiCadRoutingTools, or another third-party
    autorouter candidate provider.
12. **Delegation** follows SKILL operating rule 10. **Every routing dispatch prompt carries the
    block in `concurrency.md` "Every routing dispatch prompt must carry this block" verbatim.**
13. Routed copper alone is never a release grant; verification and review are SKILL steps 6–7.
14. **A persistent failure is diagnosed with `report_pcb_congestion_region` before any repair is
    chosen.** When a negotiated route fails and grid refinement is exhausted, **MUST call** it
    scoped to the failing nets or region: a surviving `geometry` failure can be a foreign-net
    channel hold, a placement seal, or a closed corridor, and
    `explain_pcb_connection_spatial_context` names one corridor while a cluster is decided by shared
    geometry (fields: `routing-tool-semantics.md` "Congestion diagnosis"). The ladder:
    1. **Layer-channel handoff first (the B.Cu-trunk pattern).** If a blocker net holds copper on
       the layer the connection needs (`layer_handoff` in the spatial context's
       `lever_analysis.evidence`), confirm the foreign nets can route elsewhere, then either (a)
       route the channel-critical net first via `route_order`, or (b) rip the blocking foreign nets
       (`ripup_nets`), route the critical connection, and re-route the foreign nets on the freed
       layer in the same transaction. Only within the caller's scope; otherwise `needs_user`.
    2. **Displacement next**, when `placement_variable_hint: true` and no layer/rip fix applies:
       `plan_pcb_local_displacement` / `repair_pcb_workspace_local_displacement`, with the primary
       blockers' `owner_footprint_reference` as the candidate.
    3. **Placement-invariant last**: declare expected-open **with the congestion evidence
       attached** — the aggregated `sealed` verdict and the blockers that close it.
    Record which diagnosis facts drove which action.
    To test an agent-selected escape on a board snapshot, run a separate trial:

    ```sh
    kicad-auto-mcp route-trial BOARD TRIAL_PARENT --pads START_PAD END_PAD \
      --reason "Observed obstruction and proposed repair" --signals plan.json
    ```

    For a pair stuck on fixed copper, `explore_pcb_local_channels` samples Delaunay edges
    on each selected signal layer and tests through-via sites under the board rules. Inspect
    the exit directions, blocker aliases, lengths and layer transitions. Pass one candidate's
    `guides` to `search.guides`, or use `route-trial --channel-index N` with one proposal.
    `try_waypoints` tries its ordered runs as octilinear copper and falls back to ordinary
    search if they fail. Omit the flag for soft costs alone. An empty sampled window leaves
    routability undetermined. Exploration can model the proposal's unlocked copper removals.
    Set `use_connected_copper` when either pad already reaches tracks or vias. The sampler
    can start or finish at a connected copper endpoint inside the window, after the proposed
    removals. The reported exit probes still describe the two requested pads.
    The CLI charges exploration time against the proposal's detailed-search budget. To replay
    a candidate explored with a different window or pitch, supply its guides in the proposal.

    When both pads have a measured exit but the sampled path is empty, keep the copper fixed
    and try a wider `margin_mm` and finer `pitch_mm`. Record this exploration time separately
    when comparing equal detailed-search budgets. When a pad has no measured exit, use its
    direction-specific blocker aliases to test one scoped removal in the model. If an exit
    appears, include the displaced net in the detailed trial and check both nets after refill.
    A cleared exit or a candidate with legal via sites establishes only that local geometry.

    Supply the public negotiated planner arguments in each JSON file. A second
    `--signals restore.json` can restore displaced copper before judging the decision.
    The agent chooses the pad pair, route order and unlocked blockers using the congestion
    evidence. A fresh trial records the proposal, plan receipts, remaining blockers and
    before/after measurements. Exit 0 selects the trial board in `next_board` when the
    requested pads connect, whole-board opens decrease, and no net's open count or DRC
    finding-type count rises under the original rules. Exit 1 retains the input on a
    rejected decision. Exit 2 reports a tool or input error. Read the actual failure kind
    before choosing the next proposal. In a governed workspace, replay the accepted
    proposal there to preserve the original input bindings and publication checks.
15. **Stuck detection and the run ledger.** After each failed or partial plan, append
    `{net, connection, failure_kind, blocker ids, grid_mm}` to the workspace run record. When a
    signature repeats — after a rip-up, a reorder, a finer grid or a displacement — stop repairing
    and re-verify the diagnostic model before any third attempt: the step 4 three-gate checklist,
    current routing binaries, and a fresh workspace hash.
16. **A DRC verdict you already hold is not re-read.** Every DRC-running mutation returns its DRC
    delta in its `detail_artifact`. Read `/detail/drc_delta` with `read_pcb_generation_artifact`. Judge damage by its
    `newly_introduced_violations` list (`newly_introduced_identity_count` can exceed
    `newly_introduced_count`); `baseline_identity_drift_count` alone never blocks (gate semantics:
    `routing-tool-semantics.md` "Apply outcomes and the DRC gate"). Call `read_pcb_drc_report`
    only for the full unconnected-items list of a blocked net or a board no mutation of yours
    produced. Never shell out to `kicad-cli` or parse a `.rpt` or board by hand.

## Workflow

### 1. Bind the workspace and the scope

- Confirm the routing scope is open. The pre-board placement exception is placement-only; routing on
  such a workspace needs the full `sch-review` gate first. That routing scope may run without
  `Edge.Cuts`: the router derives a padded `preboard_search_window` that bounds path search only.
  A malformed or partial `Edge.Cuts` still fails closed.
- **Identify differential pairs before any routing runs**: name convention (`*_m`/`*_p`,
  `*_n`/`*_p`, `*+`/`*-`), a declared `special_routing_profile`, a `.kicad_dru` rule, or shared
  netclass diff-pair geometry. Route them first via `plan_pcb_special_routes` /
  `route_pcb_workspace_special`, and **exclude them from every negotiated `nets` /
  `net_pad_groups` list** explicitly. The special plan owns the pair closure: it removes prior copper
  on those nets before adding the reviewed geometry, and a real apply rolls back the whole pair if
  its post-route DRC or connectivity gate introduces a failure. A pair whose escape fails the
  special pre-check belongs to the escape-profile handling in step 3, never to the ordinary router.
- **A name-convention pair whose special channel is blocked is a conflict to surface**: either do
  not route it and report `blocked`/`needs_user`, or route the polarities as ordinary signals **and**
  run `evaluate_pcb_differential_pairs` before the stage closes, recording the skew as a known
  deviation. Routing it silently and never measuring it is never acceptable.
- **Record whether placement is movable** (rule 2, "the ladder terminates").
- Read artifacts through the tools, never by guessing a JSON Pointer or walking a JSON file:
  `inspect_pcb_generation_workspace` for freshness, `read_pcb_generation_graph_slice(projection=
  "pad_pose_compact")` for pad alias/net/position/layers, the receipt's `drc_delta` for DRC. Pointer
  and projection rules: `tool-semantics.md` "Capability and graph".

### 2. Plan globally

- Run `plan_pcb_global_routes` when judging a placement before committing to it, or when feeding
  `resource_feedback` across several rounds. Otherwise skip it: the detailed routers do not read
  the coarse plan.
- A connection with no coarse path at all fails it `not_found`, named in `failure_evidence` and
  `layout_feedback.unreached_connections`. Re-run it only after the placement, nets,
  clearance/width arguments or `resource_feedback` changed.
- Its capacity, escape evidence, hotspots and order are guidance, not copper or DRC proof. **Do not
  read `success` on a global plan**: `success:false` / `status:"congested"` still carry a usable
  `detailed_route_order` and `overflow_resource_feedback`, and nothing in a congested global plan
  authorizes stopping or moving a footprint. Feed `overflow_resource_feedback` back as
  `resource_feedback` on the next round.

### 3. Route

- **Pilot.** A negotiated solve over more than 3 nets is refused with `pilot_pass_required` until a
  ≤3-net solve over a subset of its nets has been recorded with the same routing parameters. Run one
  pilot per parameter set (`concurrency.md` "Routing pilot pass"), then route large batches.
- **Plane carriers are decided at copper-order line 1.** A plane-carried net closes through its
  zone and fan-out. A single-layer GND pour uses `create_pcb_workspace_gnd_zone`; more than one
  zone (GND on two layers, GND plus a power plane) is **one** `create_pcb_workspace_zones` call with
  one entry per (net, layer). Keep `zones_block=false` and refill once after routing (step 7). A
  pour that must stay intact or act as an obstacle (a split plane, an impedance reference) is the
  one case for `zones_block=true`.
- **Choose `search.grid_mm` first**: ≈ (smallest selected pad pitch) / 4. A 0.5 mm connector gives
  0.125 → 0.1. The default 0.25 is far too coarse for a fine-pitch escape. Record the value; every
  `geometry` verdict is relative to it.
- **Two-stage grid for ordinary escapes, never for a pair.** One pass at the first-pass grid over the
  batch, then a second at half that grid over **only** the ordinary nets that drew no copper.
  Fine-everywhere exhausts the budget and converts real failures into `budget` shapes.
- **Fine-pitch escapes.** `escape.allow_neckdown=null` (default) is first-pass auto and `true` is the
  same request; only `false` turns necking off. A different `neck_width_mm` is a different plan.
  With neckdown an axial escape along the pad is tried first. A pin field too narrow for the
  nominal width fails `failure_kind:"pin_field_width"` with `fitting_width_mm`,
  `clearance_for_nominal_mm` and a hint naming `add_local_clearance_rule` scoped to the routed net.
  For connector pin fields
  prefer that rule (a confirmed decision, never below the fab floor) over hand stubs or neckdown.
  When neighbouring pins both need escapes, route those nets in one call: negotiation shares the
  pin field between them.
- **Fine grid alone does not fix a fine-pitch diff-pair escape** — it made one longer and
  via-heavier. Pair it with the pair profile's escape fields, or keep the pair on the special
  channel.
- **`route_too_long`** from `evaluate_pcb_route_quality` on an escape net is an escalation trigger:
  re-run it through the escape-neckdown / special path or the fine-grid retry.
- **Tools.** `plan_pcb_negotiated_routes` / `route_pcb_workspace_negotiated` for a batch;
  `plan_pcb_signal_route` / `route_pcb_workspace_signal` for one two-pad signal;
  `plan_pcb_multi_pad_route` / `route_pcb_workspace_net` for one multi-pad net.
- **Plane layers are reserved.** Omit `selected_layers` for ordinary signals; a batch of only power
  or only ground nets reaches its plane automatically (`layer_policy` in the result). Which layers
  are planes: `routing-tool-semantics.md` "Plane layers and plane fan-out".
- **Power rails.** Routing consumes the validated `power_tree.v1`; it never infers source vs sink
  from net names. Route only exact KiCad nets; independent rails of the same voltage stay separate;
  every `forbidden_bridges` rule is a blocking connectivity condition; a missing power tree is an
  explicit unknown, not permission to merge or split rails. A rail still on `Default` is refused
  with `needs_power_budget` unless its width is in `rules.net_track_widths_mm`: close power first ("Before the first
  copper"). On a `mixed`/`plane` rail the plane layer's number is the pour's
  minimum neck (`per_layer[...].minimum_zone_neck_mm`), never a track width. Use default topology
  and read `topology_resolution.roots`; if a rail you expect rooted is listed in
  `euclidean_mst_nets`, pass its source in `source_pad_ids`. If `plan_pcb_power_distribution` warns
  `width_exceeds_pin_field`, first propose `add_local_clearance_rule` on that footprint scoped to the
  rail (`scope: {nets: [<rail>]}`), then a
  smaller justified current (`source_limit_tradeoff`); never hand-draw around it. Resize existing
  copper only with exact `update_track_width` operations.
- **Incremental copper.** `copper_mode="incremental"` keeps existing same-net copper, routes only
  missing connections, and removes only `ripup_object_ids` / `ripup_nets`, never locked copper;
  `"replace"` re-routes the whole net. Lock (`set_copper_locked`) only a designer fixture that even a
  replace must keep. Judge an incremental call by the copper it adds (`metrics.segment_count` /
  `via_count`) and `preserved_connection_count`.
- **Signal-path topology.** A net on a declared signal path with branches (pull-ups, test points)
  routes its trunk first and tees each branch onto it (`ran_by_net: "signal_path_trunk"`,
  `routing-tool-semantics.md` topology list). Route the whole nets in one batch: no
  `net_pad_groups` two-pad trunks or temporary keepouts to keep the main path off a pull-up (rec10).
  A net report whose `trunk_through_branch_pads` is not empty means the trunk found no way round
  those pull-up pads and crossed them: treat it as a placement problem (move the part off the
  trunk line, see the `signal_path` corridor) and route again, not as a clean trunk.
- **Enclosures.** The router keeps a soft escape corridor at every unconnected pad and refuses a
  commit that seals a foreign pad (`failure_kind:"enclosure"`, top-level `enclosures`). Route the
  enclosed net first or with the enclosing one in the same batch, or move the part (rotate a level
  shifter so each side faces its own connector; move pull-ups onto the path they serve).
- **Vias.** Keep the default `allow_vias=true` / `layer="auto"`; disabling vias on a two-layer first
  pass is measured 18× slower for a worse result. Supply via geometry from project/netclass rules.
  `via_type="auto"` picks the legal class per transition; keep `through` unless the fabrication
  profile allows HDI. A two-layer board becomes four-layer only through
  `migrate_pcb_to_default_four_layer` (SKILL operating rule 1).
- **Audit `design_rules.sources` on every plan and apply receipt.** Width, clearance and via
  geometry resolve `explicit` → `project_netclass` → `builtin_default`. An unintended
  `builtin_default` means no `.kicad_pro` was found; its 0.8/0.4 via can pass DRC silently when
  `min_via_diameter` is lower.
- **Shape.** Ordinary routing is octilinear (`allow_diagonal=true` default) and every surviving 90°
  corner fails the style gate (`routing-tool-semantics.md` "Shape"); finalize first re-routes such a
  corner locally, so a style failure that remains is real geometry: do not split the batch to get
  round it (rec10 SD_D3). The dense-array 45° escape
  staircase is still open work, so read a fine-pitch failure's escape direction before calling the
  net unroutable.
- **Routing scope.** Every global or negotiated plan carries `routing_scope`: `selected_net_count`
  covers only the batch, `deferred_nets` names plane, pair and unselected nets with the next-stage
  reason. `success=true` is still partial while `deferred_net_count > 0`.
- **Connectivity is decided by the apply receipt, never by the plan.** Count openings only from the
  apply's `validation.checks.connectivity` or the connectivity artifact's `pad_checks`; do not repeat
  `check_pcb_target_pad_connectivity` after a successful apply. For zone-carried nets the evidence is
  DRC `unconnected_items`. DRC outranks the per-pair checker; read `drc_cross_check` on every
  `report_pcb_open_connections` (`routing-tool-semantics.md` "Connectivity truth").
- **Read the ratio against its denominator**: `routed_connection_count` vs
  `requested_connection_count`.
- **Read `metrics.negotiation_stop_reason`** before drawing a conclusion from the round count:
  `converged`, `max_rounds`, `repeated_state` or `time_budget_exhausted`.

### 4. Diagnose a failure and choose the repair

- **Visual-first precondition.** No coordinate read off an image enters a patch, plan or pose.
  Before any `add_track`, `move_*`, stub, rip-up or zone edit, run `read_pcb_region_slice` on the
  rendered `region_mm` and take every coordinate, alias and net from it. After the apply, re-render
  the same region and compare against the slice. Start from a picture: render the board once at low
  resolution to pick the region, then `render_pcb_region` on that rectangle with only the relevant
  layers. Pass the same layer names to the slice and use `nets` to narrow it to the repair nets.
  A net filter includes footprints with a matching pad and omits edges and keepouts.
  Treat slice continuations as next-hop evidence; expand a whole net, the full graph or a
  DRC transcript only when the repair depends on global topology.
- **Stop rule.** If a tool refuses something the render and slice show is geometrically legal (a
  blocked pair beside free space, a stub rejected by its own copper, a zero-blocker failure), that
  is a tool defect, not a design fact. Record the call and plan artifact. If the user authorized
  implementation fixes, fix and test the tool, then re-plan. When the planner still refuses and you
  can place the copper more precisely than it can, draw it as manual copper (below); otherwise
  report `unsupported`. Never mirror or hand-edit copper any other way.
- **Choosing local copper for ordinary signals.** Continue automatic routing while it connects
  more real pad pairs without regressing existing nets. A budget stop alone gives no geometric
  diagnosis. Retry when a specific change tests the cause, such as a finer grid at a narrow escape.
  When different routes leave the same group competing for one exit, use the region slice to name
  the displaced copper, its replacement and the pads it must reconnect. A current quality finding
  can also warrant a competing route on an already connected board (a clock detour or repeated
  layer changes). Once you can describe the local change, try it on a candidate. Keep the earlier
  candidate for comparison: check all affected pad pairs and the whole board after refill, then
  compare critical pad-to-pad lengths and vias among equally connected, legal candidates.
  Special routing profiles still govern their nets.
- **Manual copper** uses the same transaction for local routing, necks, escapes and via placement:
  1. For a route, cite its local routing plan or check/review finding. For `return_via` or
     `stitching_via`, cite the stitching plan and its unserved transition target ID.
  2. Render the region and read its slice. Record the geometry facts the slice and render show.
  3. Call `record_pcb_manual_copper_justification` with typed evidence, the render, facts, reason
     and judgement. Every citation must touch the region and a justified net. Together they
     must cover all justified nets. Routing needs a failed/partial plan, a current L1 finding
     or a hash-bound review finding. State the evidence, facts, reason and judgement to the user
     before apply. No per-copper approval is required.
  4. Dry-run `apply_pcb_workspace_patch(..., manual_copper_id=...)` and read `detail.checks`.
     Apply when the affected items are clear. Via-placement records admit only `add_via`.
     Copper stays locked on the record's nets inside its region. DRC and connectivity are required.
  5. Re-render, compare the slice, and inspect current geometry with `list_pcb_manual_copper`.
     pcb-review lists the span as a residual. Once a planner can place it, unlock and re-plan.
- Apply rule 1's `failure_kind` gate, then rule 2's ladder. Test the lattice first.
- **A `sealed` verdict is concluded only when all three gates pass**, on the connection's
  `primary_blockers` / `intersecting_objects`, every time:
  1. **Blocker distance.** No blocker track/via has `distance_from_centerline_mm` greater than the
     connection's `required_width_mm`.
  2. **Modeled extent.** `explain_pcb_obstacle` (with the failed route's arguments, including `net`)
     shows each blocker's keep-out as the true shape: a track reports `shape:"segment"` with
     `segment_mm` + `inflate_mm` inside `corridor_rect_mm` (`shape:"rect"` on a track means a stale
     engine binary); `modelled:false` means not an obstacle to that net.
  3. **Render.** `render_pcb_region` shows the blocker copper on the corridor. Read layers off the
     legend colours; the magenta courtyard is the real F.CrtYd polygon (a placement question), the
     thin ring around each pad is its clearance (a width/clearance question). Use
     `annotate={"pads": true}` and `nets=[…]` to label pads and copper.
  If any gate fails, fix the cause (stale binary, changed hash, wrong width/clearance) and
  re-diagnose; **never rip up or displace on a false seal.**
- **For a geometry failure that needs a repair decision, call
  `explain_pcb_connection_spatial_context` first** and read `verdict`, `available_window_mm`,
  `primary_blockers` and `placement_variable_hint`. Do not choose displacement, rip-up or
  acceptance without it. Orient the window against the pin row (rule 1 escape direction).
- When several failing connections share a region after grid refinement, run
  `report_pcb_congestion_region` and follow routing rule 14.
- For a confirmed unlocked track or via blocker, include its owning net and the open net
  in the same negotiated batch. Start with the specific objects in `ripup_object_ids`.
  When several neighboring nets need new exits, `ripup_nets` can replace their unlocked
  copper together. Compare the refilled DRC for each owner and the whole board before
  accepting the repair.
- For a pad blocker, `plan_pcb_local_displacement` plans the move **and** the reroute of its
  incident nets (`reroute` options); `repair_pcb_workspace_local_displacement(plan_id,
  dry_run=false)` replays both atomically. Supply the full ordinary incident-net pad groups to the
  planner.
- When one move is not enough, `plan_pcb_placement_repair_loop` →
  `repair_pcb_workspace_placement_loop(plan_id)`. Read `stop_reason`, `best.round`,
  `rolled_back_rounds` and `memory`; an empty `operations` list means no round beat the start, and
  `cycle_detected` means placement is not the lever.
- Use `partial_ok=true` when a failed run should keep what it routed (routing rule 9).

### 5. Express project style

- To state style (fewer vias, tidier turns, shorter, edge distance, per-layer direction), read
  `pcb_routing_style_registry`, build a `style_profile.v1`, validate it with
  `compile_pcb_style_profile`, and pass it to the negotiated router or the repair loop. Width,
  clearance, via geometry (`rules`), grid and budgets (`search`) stay explicit arguments.

### 6. Evaluate what was routed

- `check_pcb_workspace` runs the L1 deterministic checks — the same suite pcb-review reruns as gate evidence (DRC, connectivity, parity, assembly spacing, style gate, board checks).
- `evaluate_pcb_route_quality` compares finished candidates. Its score ranks and never gates; its
  `maps_to` reasons feed a profile or a repair. Send `per_net` `low`/`medium` confidence bands to
  review; the band is triage, not correctness.
- A successful `route_pcb_workspace_special` receipt already includes `differential_quality`,
  length/skew/via metrics, connectivity and DRC delta; do not re-run the evaluator or the connectivity
  checker unless the receipt says quality is unknown/blocked.
- **If any selected net matches a pair name convention (`*_m`/`*_p`, `*_n`/`*_p`),
  `evaluate_pcb_differential_pairs` must run before the stage closes, however the pair was routed.**
  Identified pairs are exempt from the board-level parallel-run proxy, so without it a pair gets no
  quality coverage. KiCad's suffix rule matches only `+`/`-` and `P`/`N`, so `*_m`/`*_p` returns
  `pair_count: 0` with no error: check `identification.near_miss_suffix_pairs` and pass those pairs
  in `declared_pairs` (`routing-tool-semantics.md` "Declaring a pair for review"). For a pair
  routed as ordinary signals, the blocking criterion is length skew (> 5 mm is a blocking finding);
  a `gap_deviation` there is a declaration artifact.
- **Scan pad acid angles on the settled board** with `evaluate_pcb_acid_angles`, after open
  connections are repaired and before declaring the candidate routed, and decide every violation
  (`routing-tool-semantics.md` "Acid angles").
- **Look at copper under connectors.** Routing under a connector body is allowed (solder mask
  covers it; the USB-C A/B row crossing is normal). For each `connector_underbody` finding, move the
  copper to another layer or out from under the body, or accept with a reason; footprint keepouts
  are already hard.
- **Decide every footprint wrap** that `evaluate_pcb_route_quality` reports in `footprint_wraps`:
  the gate ignores it; you may not (`routing-tool-semantics.md` "Footprint wraps").
- **Same-net collinear overlap.** Every `add_track` commit already skips or trims copper that
  same-net, same-layer, collinear copper of at least its width covers (receipt: `skipped` /
  `trimmed` / `overlaps_narrower_copper` per operation). Copper that entered the board another way
  still double-counts length: run `evaluate_pcb_track_overlaps` before reading net lengths or
  tuning, and collapse what it reports with `cleanup_pcb_workspace_track_overlaps` (dry-run first;
  locked copper is untouched). The cleanup preserves branch endpoints on the covering track.
  Check the saved board for dangling ends as well as remaining overlap and open nets.

### 7. Zones and fill

- **Pour several zones in one mutation with `create_pcb_workspace_zones`.** A per-region
  solid/thermal split is several non-overlapping zones on one layer, and a net may own several such
  zones on one layer (a GND pour split around a MIPI corridor). Double-sided GND is **one** call
  with two entries (`F.Cu`, `B.Cu`), never two `create_pcb_workspace_gnd_zone` calls.
- **GND zones use the same `pad_connection` on every layer, and prefer `thermal`.** A
  `thru_hole_only` pour around a fine-pitch THT connector can split into islands. A pour that still
  fragments into disconnected polygons is a red flag: resolve it through `pad_connection` /
  `min_thickness_mm`, and place stitching vias for the L1 transitions off-pad (`via_in_pad_policy:forbid` governs the
  search only, not a patch apply). A fragment the refill leaves is a counted `zone_fragment` open
  (`routing-tool-semantics.md` "Zone-fragment opens"): tie it to the net (plane fan-out of those
  pads, or a via in it); a refill never joins it.
- **Zone outlines are caller-supplied until `Edge.Cuts` exists**: on a pre-board candidate, or one
  with malformed/partial `Edge.Cuts`, pass `outline` on every create/update.
- **A fill is a snapshot.** Every track or via added afterwards leaves it stale
  (`/detail/drc_delta/drc_phase` is `intermediate` in the apply artifact, which defers only zone-citing
  findings). To judge a stale board without mutating it, `read_pcb_drc_report(refill_zones=true)`
  refills on a temp copy; that result is not the board's DRC evidence. Refill with **one**
  `update_pcb_workspace_zone(refill=true)` (or a `fill_zones` op) per checkpoint, never one call per
  layer. Compare each untouched zone's `filled_polygon_sha256` in the detail artifact at `/detail/zone_fill/zones` against
  the previous fill; equal hashes prove it unchanged.
- The final refill DRC (`drc_phase="final"`) is unfiltered and must have zero deferred findings.
  The DRC schedule is `tool-semantics.md` "DRC schedule".
- After fill, `analyze_pcb_postfill` gives filled-polygon membership, islands, neck estimates and
  sampled return-path evidence. **`served_pad_count` is not a connectivity ratio**; connectivity
  comes from DRC `unconnected_items`.
- `plan_pcb_stitching_vias` plans the vias plus a refill; `stitch_pcb_workspace_vias(plan_id)`
  (copper-order line 6) previews by default and its real apply refills. A transition is served
  when the return via spans and touches both reference fills within the L1 policy radius.
  Cite a `no_legal_site_within_radius` target for manual return copper. A reference-net
  change needs a coupling path and a missing reference needs plane repair.
- Repair only concrete DRC/unconnected failures or an explicit sourced special requirement
  (routing rule 10).

### 8. Stage result

Carry into SKILL step 6: the candidate path and hash; the applied patch receipts; the
routing `plan_id`s; the `style_profile.v1` used; the connectivity evidence for every selected pad
group; the `pcb_route_quality.v1` summary with its low/medium-confidence nets; the
`pcb_diff_pair_quality.v1` evidence when any pair was routed; the run ledger; any locked designer
fixtures and local clearance rules added; and, when anything is still open,
`unrouted_connections` with each entry's `failure_kind`, named `blockers`, and the repair they
imply.

Do not report a routed candidate as verified: SKILL step 6 closes the mutation.

## Status semantics

- `routed`: every selected connection has copper and the connectivity evidence for each selected
  pad group is present at the final candidate hash. Not a release grant and not a DRC verdict.
- `partially_routed`: a partial commit was applied and improvement is still plausible — some rung of
  rule 2's ladder has not been tried or proved insufficient. Read `unrouted_connections`.
- `capacity_limited`: a partial commit was applied **and** the ceiling was measured — several
  distinct orders converged on the same `routed_connection_count` and the remaining failures are
  `geometry`-shaped. Report the orders tried, the count they reached, the selection criterion, and
  which repair (rip-up, displacement, a layer, a relaxed constraint) would raise the ceiling.
- `budget_limited`: the run only exhausted its budget and proved nothing. Raise it and retry; do not
  report unroutable and do not move a footprint on it.
- `blocked`: a connection is closed **at a stated `grid_mm` that already satisfies rule 2 step 1**
  and the named repair path is unavailable or needs confirmation, or a hard constraint/lock prevents
  the requested routing. Report the finest grid tried.
- `stale`: the candidate hash changed; re-read and replan.
- `unsupported`: a required routing, via, special-net or zone capability is absent, or a tool
  defect blocks a geometrically legal step (step 4 stop rule).
- `needs_user`: relaxing a hard constraint, a high-risk netclass change, or a waiver is required.

Never report `routed` as `release_ready`. Release is decided only by a published `pcb_review.v1`
whose `gate_result.release_allowed` is true and whose `gate_result.input_hashes.board` equals the
candidate hash.
