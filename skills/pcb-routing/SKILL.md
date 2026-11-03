---
name: pcb-routing
description: Route copper on a KiCad PCB generation candidate for the kicad-auto project — global corridor planning, negotiated detailed routing, two-pad and multi-pad ordinary signals, plane fan-out and power rails, through-via transitions, style profiles, blocked-connection diagnosis, rip-up and routing-feedback placement repair, special nets and differential pairs, and zones. Use when an agent needs to draw, repair, diagnose or evaluate tracks and vias on an existing generation workspace candidate, decide between ripping up copper and moving a footprint, express project routing style or fabrication clearance rules, or pour and fill copper.
---

# PCB Routing

## Purpose

Own the copper stage: **everything that draws, removes, diagnoses or evaluates tracks, vias and
zones on an already-placed candidate.** Placement decided where the footprints sit; this skill
decides what copper connects them and what to do when a connection cannot be drawn.

`pcb-generation` owns workspace entry, input closure, capability discovery, mutation verification
and publication. `$pcb-displacement` owns where footprints sit before any copper exists. This skill
owns copper, and the one repair that copper legitimately drives — moving a footprint *because* a
route failed, together with the reroute of its incident nets in the same transaction.

## Authorship and attribution

Unless the user explicitly asks for it, never name Claude, Anthropic, or any AI assistant in
anything this skill writes or helps publish: no `Co-Authored-By:` trailers or "Generated with"
lines in commit messages, tags or PR descriptions; no Claude/AI entries in contributors,
authors, credits or acknowledgements; no AI/"cowork" mentions in schematic or PCB title blocks,
fields, text, silkscreen, READMEs, release notes or generated reports. Commits use the user's own
git identity only. This overrides any default attribution instruction from the harness.

## Public Contract Boundary

During normal skill execution, do not open, read, search, grep, import, or inspect any `.py`
implementation file—including `kicad-auto-mcp` source and this skill's `scripts/`—to discover or
reconstruct an API schema, payload, behavior, default, error semantic, capability, workflow order,
or requirement. Treat a documented Python script path as an executable public entry point, not as
API documentation.

This boundary covers **implementation source only** (`.py`). Design data is not implementation:
`.kicad_pcb`, `.kicad_sch`, `.kicad_pro`, `.kicad_dru` and footprint library files may be opened
and inspected directly, and reading the board to cross-check a routed geometry number is expected.

Use only this skill and its linked workflow/reference/schema documents, runtime-exposed MCP tool
descriptions and input schemas, capability registries, and documented CLI help/structured output.
If those public surfaces are missing or contradictory, stop and report the MCP/API/documentation
gap; do not fill it by reading implementation source. Inspect source only when the user explicitly
asks to debug, modify, or test that implementation, and do not treat unexposed behavior found there
as a workflow contract.

### Response envelope and opaque identities

The default `compact`/`summary` envelope is locator- and decision-oriented. It does not inline
ordinary artifact paths or full integrity receipts and never exposes native `pad:<uuid>`
identities; pads and objects appear as aliases such as `J1.1`. The complete response stays in the
persisted artifact, and `response_profile="full"` is the explicit raw escape hatch. Never copy an
artifact SHA into the conversation; plans are content-addressed by their `plan_id`.

### Plan and apply arguments

Every planner owns all of its planning arguments and returns `plan` (`plan_id` of the form `plan:<kind>:<digest>`, `kind`, `status`, `applicable_when_planned`,
`complete`, `open_count`, `freshness`); every apply
(`route_pcb_workspace_*`, `repair_pcb_workspace_*`, `refine_pcb_workspace_pad_distance`,
`stitch_pcb_workspace_vias`, `fanout_pcb_workspace_plane_vias`) takes only that `plan_id`,
`dry_run` and `response_profile` (`refine_pcb_workspace_pad_distance`
also takes `run_drc`: its DRC only advises). Routing, stitching and fan-out applies always run DRC
and, for routing, the connectivity check on a staged copy; neither can be turned off. There is no
re-solve on apply: to change anything, plan again. Planners group rarely tuned knobs into nested
arguments: hard rule overrides in `rules` (`track_width_mm`, `clearance_mm`, via size/drill,
`net_track_widths_mm`, `net_clearances_mm`, `edge_clearance_mm`, `zones_block`), solver grids and
budgets in `search` (`grid_mm`, `max_expansions_per_connection`, `route_order_policy`, ...),
fine-pitch levers in `escape` (`allow_neckdown`, `neck_width_mm`), the via
keepout in `high_speed_keepout` (`nets`, `keepout_mm`, `exempt_nets`), and a repair's reroute in
`reroute`. A bare knob name below means that field; the tool's published schema shows where it lives.

## Required references

- `references/tool-semantics.md` before calling routing tools or interpreting their output. It
  carries the cross-tool semantics: copper modes and locked copper, pin-access reservation,
  local clearance rules, plane fan-out, power topology, the time-budget ceiling, connectivity truth, the pair-review declaration and the
  acid-angle loop. Discover tools and parameters from the MCP server's published schemas
  (`get_tool_input_schema` only for a tool the profile or phase hides).
- `references/concurrency.md` before the first solve over more than 3 nets with a new parameter
  set, and before any delegation. It carries the pilot rule, the dispatch block every routing worker prompt must carry,
  and the mandatory return set.
- `references/measured-evidence.md` is **not** part of a normal run. It holds the measurements
  behind these rules (`§E1`–`§E16`); read a section only to defend or revisit a decision.
- `../pcb-generation/SKILL.md` operating rules 5–6 for the apply-receipt checks and mutation
  verification. This skill never creates a workspace and never publishes.
- Schemas under `../../docs/contracts/pcb-generation/schemas/` when interpreting a routing artifact:
  `pcb_layout_feedback.v1`, `pcb_route_quality.v1`, `pcb_diff_pair_quality.v1`,
  `pcb_local_displacement_plan.v1`, `pcb_joint_displacement_plan.v1`,
  `pcb_placement_repair_loop.v1`, `style_profile.v1`, `special_routing_profile.v1`, `.v2`.

## Copper order (quick path)

Each line is one or more hash-bound plan→apply rounds; every apply passes `dry_run=false` and is
checked for `applied: true`.

1. Plane zones on the plane-role inner layers, created right after placement (`zones_block=false`).
   The zone net is what tells a GND plane from a power plane.
2. Differential pairs. An open plan stays applicable after another apply as long as nothing
   within 2 mm of its copper, on its nets, or among the objects it targets changed; pairs in
   different areas can be planned together and applied in turn. A plan refused as stale was
   crowded by the copper just applied: re-plan it.
3. Decoupling and plane fan-out: `plan_pcb_plane_fanout` → `fanout_pcb_workspace_plane_vias` per
   `plane_connected` net,
   before ordinary signals take the space next to the pads. It places dogbone vias on octilinear
   stubs (straight or a 45° dogleg, never any-angle), gives each
   decoupling cap its own via on the side facing the partner-net via, and lets other same-net pads
   within `cluster_mm` share one. Pass `high_speed_keepout` (`nets`: pair nets, globs allowed) here
   and on every later routing plan. Treat
   `degraded` (long stub) and `unserved` pads (with `reason`) as findings to fix.
4. Track-carried power rails (`power_track`, netclass applied first). The default topology gives a
   single-source rail `source_rooted_tree` (trunk at rail width, logic/pull-up branches at signal
   width); read `topology_resolution`. Route small local nets around small parts (oscillator, LDO
   EN, level shifter) before a many-pad rail that passes them.
5. Signals in negotiated batches as large as the time ceiling allows (default `time_budget_ms`
   100000), each passing `high_speed_keepout` once MIPI/USB pairs exist. Pin-access
   reservation keeps every unconnected pad an escape corridor, so large batches no longer seal
   foreign pads, and thermal-spoke reservation keeps the minimum spokes of other nets' pads in a
   thermal pour (`metrics.thermal_spokes_reserved`); DRC after the fill judges `starved_thermal`.
6. Outer GND pours, `plan_pcb_stitching_vias` → `stitch_pcb_workspace_vias`, one refill, final DRC.

Routing is incremental by default (`copper_mode="incremental"`): existing same-net copper stays and
only missing connections are routed, each ending on whichever pad or existing copper of the two
islands is cheapest to join. Locking is a rare designer-fixture tool, not a routine step.
For a connector pin field too narrow for the rail width, prefer `add_local_clearance_rule` over
hand stubs or neckdown. The rest of this skill explains each step and what to do when one fails.

## The four rules that define this stage

### 1. A failed route says *why* it failed, and the reason picks the repair

Never escalate on "the route failed". Read `failure_kind` first:

- **`budget`** — the search was cut off and proved nothing. Raise `search.max_expansions_per_connection`
  and retry. A run whose failures were all budget-shaped reports `layout_feedback.required=false`,
  and its blocker attribution is weak: the search may have stopped before reaching the real wall.
- **`geometry`** — the search exhausted the reachable space **on the current `grid_mm` lattice**.
  That is not "closed in continuous geometry": a fine-pitch escape whose legal centreline window
  contains no lattice point reports `geometry` and routes untouched one grid refinement later
  (§E5). Read `geometry` as **closed at this resolution**: refine the grid (rule 2 step 1) before
  treating it as closed. If the record carries `grid_limited: true` or
  `failure_kind: "lattice_exhausted"`, follow the field literally: refine on the lattice verdict,
  and treat a `geometry` verdict from a build that emits those fields as a real closure.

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
  from foreign nets that hold it (operating rule 14).
- **Perpendicular / outward** — the pad's exit into open space is not width-bound: a 0.5 mm pad's
  outward exit carries a 0.5 mm track. The router was closing the wrong direction.

Only after (a) the full-width outward escape, (b) a necked solve, and (c) a layer/via change (plus
the rule 14 handoff) may a source-envelope connection be recorded as placement-invariant open.
Worked example: §E10.

Then read each open connection's `blockers` (the engine's `failure_evidence.blockers`: the objects
on the straight line between its pads that the routed width breaks a rule against, each with its
`alias`, object `kind` and the `violation`) and choose the repair by what the object is:

| Blocker | What it is | What to do |
|---|---|---|
| `track` / `via` with an `alias` | copper already on **your** board | pass the alias to `ripup_object_ids` and re-negotiate |
| `pad`, `keepout`, `board_edge`, `board_cutout` | footprint copper or a board boundary | escalate to routing-feedback displacement of the owning footprint (the pad alias names its reference) |
| `track` / `via` with no `alias` | copper this run placed for another net | **never** hand it to a rip-up; reorder or re-plan (below) |
| `violation: "thermal_spoke"` | a reserved thermal spoke of another net's zone-connected pad | route another way, or make that pad's/zone's connection solid |

`failure_kind:"enclosure"` names `enclosed_pad` and `enclosing_net` (step 3 "Enclosures"); a
failure with no `blockers` and no enclosure record still needs a render.

**Re-planning around this run's copper.** Move the net that owns the most pads on the congested device to the
front of `route_order` so it claims the channel while it is empty. Expect the loss to **move, not
disappear**, and say so: a reorder that trades one open connection for another is a correct outcome,
not an improvement. When orders tie on `routed_connection_count`, choose by damage: (1) leave the
opening on the net with the fewest pads, (2) then fewer vias, (3) then shorter total length. Record
the criterion with the order.

### 2. Cheap repairs before expensive ones

Each step is reached only when the one before it is proved insufficient:

1. **refine `grid_mm`** — for a `geometry` (or lattice) failure in a pad escape of **≤0.5 mm pitch**
   with `grid_mm > pitch/4`. Halve it and retry on the failing nets only (two-stage grid, step 3).
   It costs solve time only and stays available on a fixed-placement input. The blockers will not
   suggest it: a lattice-exhausted escape names the connector's own neighbouring pads, which reads
   as a displacement case.
2. **more budget** — for `failure_kind="budget"` only;
3. **reorder / re-negotiate** — the negotiator already rotates order and raises history cost, so by
   the time it exhausts, ordering has been tried;
4. **rip up copper** — a `track` / `via` blocker with an alias, exact ids, no footprint moves;
5. **move a footprint** — `plan_pcb_local_displacement`, then joint displacement, then
   `plan_pcb_placement_repair_loop`.

When step 1 is exhausted and the failure persists, the first move is a diagnosis:
`report_pcb_congestion_region` (operating rule 14), before steps 4–5 and before any `blocked`
declaration.

**Loss conservation between steps 3 and 4.** When genuinely different orders converge on the same
`routed_connection_count`, differing only in which connection is open, the board has hit a
channel-capacity ceiling. Read the orders already tried from `attempts`; two convergent orders are
enough evidence. The question becomes "which segment loses" (rule 1 criteria). Steps 4–5 change
capacity, so reach for them only knowing they must raise the ceiling.

Step 5 destroys **all** copper on **every** net incident to the moved footprint and rebuilds it in
the same transaction. A `style_profile.v1` `repair_strategy` tier prices that trade only as a
tie-break under routability and placement legality.

**The ladder terminates when the next step is forbidden.** Record at scope binding whether
displacement is permitted: a locked or anchored footprint, a caller instruction, or a README/handoff
naming placement as fixed makes step 5 unavailable. A routing test template is **not** automatically
fixed-placement; read its README / ROUTING-BRIEF (some, like routing-test-template-v2, state that
footprint poses are run variables and leave every footprint `locked: false`). Before a `blocked`
report, confirm step 1 was taken; loop back to it once, never to steps 2–3. When the repair the
blockers point to is the forbidden one, report `blocked` with the connection, `failure_kind`, the
footprints owning the named pad blockers, the invariant that forbids moving them, and the finest
`grid_mm` tried. Reopening placement is `needs_user`.

**On a movable input, a `blocked` report must prove the ladder was walked:** run a read-only
`plan_pcb_local_displacement` or `plan_pcb_placement_repair_loop` first and record its result
(§E10).

Same-net copper is **free**: it is excluded from its own net's obstacle set, so ripping a sibling
edge of the same net to re-choose its topology costs nothing. Cross-net rip-up has a price.

### 3. Style is bounded and registered; hard rules are arguments

A `style_profile.v1` carries only registered, bounded factors and reaches per-step A\* cost, the
A\* action set, and candidate ranking weights. It can never relax clearance, track width, via
geometry, keepouts, locked state, layer count, DRC severity or a waiver; compilation fails closed.

Fabrication rules are **explicit arguments** (fields of the planner's `rules`), resolved from the
project on every call:

- `edge_clearance_mm` — the tools read Board Setup `min_copper_edge_clearance` from `.kicad_pro` and
  never route below it; a smaller explicit value is rejected, a larger one tightens.
- `net_clearances_mm` — netclass clearances above the scalar resolve automatically
  (`design_rules.net_clearances`); an explicit map (keys: codes, names or globs; an unmatched name
  errors) only tightens. Two nets keep the larger of their clearances.
- `net_track_widths_mm` — per-net width (keys: codes, names or globs; an unmatched name errors).
  Every net keeps its `.kicad_pro` netclass width unless the map names it; a net in no sized class
  uses `track_width_mm`. A netclass width is a **target**, not a floor: at a
  fine-pitch escape it can neck (`necked: true`, a recorded deviation) or exit outward at full width
  (rule 1). `netclass_width >= pitch` is never a verdict that the net cannot route.
- `zones_block` — treat foreign filled copper as an obstacle. Off for a pour that re-fills around
  new tracks; on for one that must stay intact (a split plane).

If DRC reports `copper_edge_clearance` on routed copper, Board Setup changed after the plan was
solved: re-plan, do not waive.

Name nets with `nets` (names, `net:<code>` or codes) or give `net_pad_groups`, never both. Every
pad argument (`net_pad_groups`, `pad_ids`, `start_pad_id`, `end_pad_id`, `source_pad_ids`, stub
`pad_id`) accepts the `reference.number` alias (`U1.3`, `J2.22`). Verify a name with
`resolve_pcb_pad_refs`; it lists every pad of a bare reference and reports
`no_footprint_on_board` / `ambiguous_pad` / `no_such_pad`.

**Routing order has a computed default.** With no `route_order`, `search.route_order_policy="auto"`
orders units -- a net, or a differential pair as one unit -- by routing tier first (0 high-speed,
clock, analog-sensitive; 1 power trunk, switching; 2 ordinary; 3 low-speed), then
`footprint_count * (1 + competitor_count)`, span and net code. The role comes from the project's
netclass role map, then the semantic handoff's `signal_paths` class, then the netclass name, then
the net name; a disagreement between the first two comes back as `role_findings`. Each row of
`route_order_resolution.nets` names its `role` and `tier`. `"planner"` leaves the request order. An
explicit `route_order` wins; record why you set it. `search.bus_groups` keeps each declared bus
contiguous in any of these orders. The engine does not reorder: every negotiation round routes in
this order (a pair at its earlier net's place), and a negotiation that does not converge keeps the
higher tier first. Rationale: `references/tool-semantics.md` "Naming nets, and the order they route
in".

**Leave power-pin escapes before boxing them in.** Tier 0 (pairs, clocks) routes before power, so a
pair or bus that runs past an IC's power or ground pins can wall them in. Before a pass that routes
pairs or clocks next to a power pin, check that pin has an escape left (or route its fan-out /
plane via first with an explicit `route_order` or `fanout_pcb_workspace_plane_vias`); a boxed-in
power pin costs a pair rip-up later.

**Soft corridors and plane damage.** `search.guides` passes soft corridors per net (for example a
`plan_pcb_global_routes` corridor polyline, half-width at least 0.75 of its coarse cell): a step
outside its net's corridors costs `outside_factor` (>= 1) times its price, inside is unchanged, and
the area around the net's pads is exempt. Pair nets are skipped unless `include_pairs`.
`search.plane_damage` names the pour net and the layers it will be poured on: track there and vias
whose antipads leave less than `min_web_mm` of plane copper cost more. Both are refused with
`engine_capability_missing` by an engine that does not declare them.

### 4. Route the first pass deterministically

Run the first pass with the deterministic default profile and ship that result. There is no strategy
search (the GA/TPE search was removed); style is stated through a `style_profile.v1`, never chosen
by a search.

## Operating rules

1. Never mutate the active board. Work only inside a `pcb-generation` workspace candidate and verify
   the candidate hash matches `workspace.json` before planning. A changed hash is `stale`.
2. Call `pcb_generation_capabilities(response_profile="compact")` and confirm the routing, via and
   zone capabilities before planning. A missing capability is `unsupported`; do not fall back to
   hand-editing tracks or S-expressions. The one sanctioned hand copper is a designed escape stub
   added with `add_track locked=true` after `add_local_clearance_rule` and the router's neck both
   failed (step 4 stop rule).
3. Route only what the caller selected, each net on its own path:
   - differential, length-matched, impedance-controlled, RF and sensitive-analog nets: the special
     router (rule 4); a clock is special only when a sourced constraint exists;
   - `power_track` rails with an applied power netclass: the negotiated router, in their own batch;
   - `plane_connected` nets (classifier `plane_mode`; GND or a rail that owns a pour on a
     plane-role layer): the zone plus `fanout_pcb_workspace_plane_vias`. Routing one pad-to-pad is
     refused with `plane_net_use_fanout`;
   - everything else: the ordinary routers.
4. Keep special nets on their own path. `plan_pcb_special_routes` runs only with a non-empty
   evidence-bound `special_routing_profile.v1`/`.v2`; a constraint failure returns no committable
   operations. A `differential_pair` profile routes the pair as a rigid corridor (coupling and
   equal length by construction), so the pair routes **first**. **Never hand a differential pair to
   the ordinary negotiated router** — the two polarities route independently and the skew comes
   back (§E8).
   - `target_spacing_mm` is the **centre-to-centre** pitch (width + gap), not the gap.
   - `coupling` is required: `continuous`, or `independent_fallback_allowed` only for a low-speed
     CAN/RS-485/LIN pair whose source does not require coupling (the pair may then route as two
     independent lanes). Evidence notes never decide it.
   - An impedance target's width and gap come from the fabricator's calculator for the named
     stackup (`calculate_jlcpcb_l1_differential_pair` for a JLCPCB L1 pair), recorded with a status
     and recalculated on any stackup, layer, mask, route-form or gap change — never from a generic
     formula (`references/tool-semantics.md` "Impedance geometry comes from the fabricator").
   - **Any pad pitch outside the coupled-spacing band needs an escape region.** Compare the two
     polarity pad centres at both ends with `target_spacing_mm ± spacing_tolerance_mm`; when either
     end is outside, set `escape_radius_mm` and `minimum_track_width_mm` (equal to the track width
     for spacing-only fan-in/out, smaller for a real neckdown). Missing/illegal escape fields fail
     closed.
5. Plan, inspect, then apply that exact artifact through the workspace transaction. Apply never
   re-solves or rebuilds operations from a compact receipt.
   - **Every pair:** solve the planner against the **workspace candidate**
     (`workspace.json` → `candidate_board.path`); a plan solved against any other board is refused
     at apply. The plan is the preview. Apply with `plan_id` and `dry_run=false`, nothing
     else: the plan owns its nets, pads, profile, rules and budgets. A
     replay is refused if the candidate, its board constraints or its project design rules
     (netclasses, board design settings, `.kicad_dru`) changed after planning -- for example after
     `apply_pcb_power_distribution_rules`, `set_netclass_fields` or `add_local_clearance_rule`;
     plan again against the current state. A plan from another planner is refused by kind.
   - Without `dry_run=false` an apply previews, writes nothing, and still returns
     `success: true`.
   - **Outcome:** assert `applied is true` and that `effects.written.board` moved (pcb-generation
     rule 5). `validation.checks` lists `drc` and `connectivity` with their status and counts; the DRC
     delta is `detail.drc_delta`, the connectivity evidence is the patch's
     `patch-NNNN-*-connectivity.json`. A refused apply is an error (`validation_rejected`,
     `rejection` names the check; `failure_evidence` points at the kept evidence) and wrote nothing. Every
     apply changes the board hash and stales every other open plan: plan and apply one at a time. A
     failed plan's artifact is `applicable: false` with no sha256; applying it returns
     `plan_not_applicable`.
   - **Plan responses** always carry the canonical `unrouted_connections` (pad aliases, `net_name`,
     `failure_kind`); read that, not `routes` / `partial_routes`. A claimed route whose plan copper
     does not connect is listed there as `post_solve_disconnected` (plan `success: false`).
   - **`time_budget_ms`** must stay below the routing transport timeout
     (`KICAD_AUTO_ROUTING_TIMEOUT_S`, default 120 s) minus 10 s; a larger value is rejected
     with `time_budget_exceeds_transport_timeout`. The default is 100000.
6. Use exact UUID-backed IDs or aliases for every rip-up. Reject missing, ambiguous, or locked
   targets, and never rip up copper the selected nets do not own.
   - A negotiated rip-up may reject UUIDs the graph still reports: KiCad merges overlapping
     duplicates at save. Do not retry the negotiated rip; remove through `apply_pcb_workspace_patch`
     (`remove_track` / `remove_via`), which resolves against the current disk board.
   - When a net's own prior copper is the blocker, remove it with the patch op
     `remove_net_copper {net, include_locked:false, region_mm?, dangling_only:false}` (receipt
     `macro_receipts`), or route with `copper_mode="replace"`, then re-negotiate the clean net
     once. `dangling_only:true` clears DRC `track_dangling` / `via_dangling` residue (semantics:
     `references/tool-semantics.md` "Copper modes and locked copper").
7. **Diagnose before escalating.** A displacement proposed without a `geometry` verdict and a named
   `displacement` blocker is a guess; moving a footprint on a budget-shaped failure destroys working
   copper for nothing.
8. A failed route returns no committable operation set unless `partial_ok=true` was requested.
   Never partially apply a failed operation set by hand.
9. `partial_ok=true` does not make a net partly connected — the net is **failed**. The apply's
   `success: true` only says the routed subset committed; `complete: false` and `remaining` (the
   open connections) say what is still open.
10. Do not restart broad routing to chase a cosmetic zone island, neck, thermal or inferred
    return-path preference. After fill, handle concrete DRC failures, explicit unconnected results
    and sourced special requirements only.
11. Do not integrate or fall back to Freerouting, KiCadRoutingTools, or another third-party
    autorouter candidate provider.
12. **Delegation.** Delegate a read-only scope to a fresh-context sub-agent when it will digest more
    than one plan artifact or DRC transcript, run more than one trial solve, or read a corridor set
    or occupancy dump; otherwise run it inline. Net count is the wrong quantity (§E2). If the host
    has no sub-agent launcher, run the scope serially without dropping any of it. **Every dispatch
    prompt carries the block in `references/concurrency.md` "Every routing dispatch prompt must
    carry this block" verbatim.** Never delegate a mutation, a freshness decision, or a
    confirmation.
13. Hand back to `$pcb-generation` for mutation verification, publication and the `pcb-review`
    handoff. Routed copper alone is never a release grant.
14. **A persistent failure is diagnosed with `report_pcb_congestion_region` before any repair is
    chosen.** When a negotiated route fails and grid refinement is exhausted (still `sealed` /
    `not_found`), **MUST call** it scoped to the failing nets or region. A surviving `geometry`
    failure can be a foreign-net channel hold, a placement seal, or a closed corridor, and
    `explain_pcb_connection_spatial_context` names one corridor while a cluster is decided by shared
    geometry. Return fields: `references/tool-semantics.md` "Congestion diagnosis". The ladder:
    1. **Layer-channel handoff first (the B.Cu-trunk pattern).** If a blocker net holds copper on
       the layer the connection needs (the spatial context's `layer_handoff`), confirm the foreign nets can route elsewhere, then either (a) route the
       channel-critical net first via `route_order`, or (b) rip the blocking foreign nets
       (`ripup_nets`), route the critical connection, and re-route the foreign nets on the freed
       layer in the same transaction. Only within the caller's scope; otherwise `needs_user`.
    2. **Displacement next**, when `placement_variable_hint: true` and no layer/rip fix applies:
       `plan_pcb_local_displacement` / `repair_pcb_workspace_local_displacement`, with the primary
       blockers' `owner_footprint_reference` as the candidate.
    3. **Placement-invariant last**: declare expected-open **with the congestion evidence
       attached** — the aggregated `sealed` verdict and the blockers that close it.
    Record which diagnosis facts drove which action. Worked example: §E10.
15. **Stuck detection and the run ledger.** After each failed or partial plan, append
    `{net, connection, failure_kind, blocker ids, grid_mm}` to the workspace run record. When a
    signature repeats — after a rip-up, a reorder, a finer grid or a displacement — stop repairing
    and re-verify the diagnostic model before any third attempt: the step 4 three-gate checklist
    (`explain_pcb_obstacle`, arithmetic, `render_pcb_region`), current routing binaries, and a
    fresh workspace hash (§E11).
16. **A DRC verdict you already hold is not re-read.** Every DRC-running mutation returns
    its DRC delta in `detail.drc_delta` (or, refused, in `failure_evidence`), including `newly_introduced_violations` with type, severity and
    cited objects, plus `after_counts_by_type` and `after_unconnected_count` for the whole board.
    Judge damage by the named list (`newly_introduced_identity_count` can exceed
    `newly_introduced_count`); `baseline_identity_drift_count` alone never blocks. The delta is
    against the board just before the apply (`detail.drc_delta.baseline_source`); only attributable
    errors or new unconnected items on written nets block, warnings never do, and a blocked apply
    is a `validation_rejected` error that wrote nothing. Call
    `read_pcb_drc_report` only for the full unconnected-items list of a blocked net or a board no
    mutation of yours produced. Never shell out to `kicad-cli` or parse a `.rpt` or board by hand.

## Context Reset Between Workflow Steps

Authoritative state is `workspace.json`, the candidate board and the workspace artifacts on disk,
not this conversation. Between steps you may drop the accumulated history and re-derive. A
remembered corridor, congestion map or failure region is not evidence; re-read the artifact.

Carry across a reset only these fields, verbatim: the requested routing scope and the selected pad
groups; project root, workspace ID and `workspace.json` path; the candidate hash; `path` + `sha256`
for the global plan, routing plan, style profile and any worker findings packet; open confirmation
IDs; the repair round already consumed plus the no-improvement count; the run ledger path; and, when
a partial commit was applied, the `unrouted_connections` list.

Do not reset mid-transaction, between an apply and its round-trip/DRC/connectivity audit, or inside
the repair loop unless the consumed round and no-improvement count have been written through
`checkpoint_pcb_generation_workspace(dry_run=false)` first.

## Workflow

### 1. Bind the workspace and the scope

- Take an existing `pcb-generation` workspace candidate; do not create one here. Verify the
  candidate hash against `workspace.json`.
- Confirm the routing scope is open. The pre-board placement exception is placement-only; routing on
  such a workspace needs the full `sch-review` gate first. That routing scope may run without
  `Edge.Cuts`: the router derives a padded `preboard_search_window` that bounds path search only.
  A malformed or partial `Edge.Cuts` still fails closed.
- Classify every selected net per operating rule 3 and record the classes.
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
  deviation. Routing it silently and never measuring it (the r3 run: 10 mm skew) is never
  acceptable.
- **Record whether placement is movable** (rule 2, "the ladder terminates").
- Read artifacts through the tools, never by guessing a JSON Pointer or walking a JSON file:
  `inspect_pcb_generation_workspace` for freshness, `read_pcb_generation_graph_slice(projection=
  "pad_pose_compact")` for pad alias/net/position/layers, the receipt's `drc_delta` for DRC. Pointer
  and projection rules: `../pcb-generation/references/tool-semantics.md` (§E14).

### 2. Plan globally

- Run `plan_pcb_global_routes` when judging a placement before committing to it, or when feeding
  `resource_feedback` across several rounds. Otherwise skip it: the detailed routers do not read
  the coarse plan.
- Cells around a connection's own pads always let it through (the detailed router owns the
  escape), so a pin field finer than the coarse grid does not fail the plan. A connection with no
  coarse path at all fails it `not_found`, named in `failure_evidence` (`start_pad_id` /
  `end_pad_id`) and `layout_feedback.unreached_connections`. Re-run it only after the placement,
  nets, clearance/width arguments or `resource_feedback` changed.
- Its capacity, escape evidence, hotspots and order are guidance, not copper or DRC proof. **Do not
  read `success` on a global plan**: `success:false` / `status:"congested"` still carry a usable
  `detailed_route_order` and `overflow_resource_feedback`, and nothing in a congested global plan
  authorizes stopping or moving a footprint.
- `overflow_resource_feedback` is keyed exactly as `resource_feedback` expects; feed it back on the
  next round.

### 3. Route

- **Pilot.** A negotiated solve over more than 3 nets is refused with `pilot_pass_required` until a
  ≤3-net solve has been recorded with the same routing parameters over a subset of the solve's nets; a ≤3-net solve records
  itself. A pose nudge or unrelated patch no longer re-arms it. Run one pilot per parameter set
  (`references/concurrency.md`: representative connections, viability fields, recorded verdict),
  then route large batches. A `plan_id` replay is exempt. A full solve at unproven parameters is the
  largest measured waste in this stage (§E1).
- **Plane carriers are decided at copper-order line 1.** A plane-carried net closes through its
  zone and fan-out; plain-track GND does not connect (§E6). A single-layer GND pour uses
  `create_pcb_workspace_gnd_zone`; more than one zone (GND on two layers, GND plus a power plane)
  is **one** `create_pcb_workspace_zones` call with one entry per (net, layer). Zone mechanics are
  step 7. Because the plane zones exist before signals, keep `zones_block=false` and refill once
  after routing; between a signal apply and that refill its `detail.drc_delta.drc_phase` is `intermediate`
  and defers only zone-citing findings (step 7). A pour that must stay intact or act as an obstacle (a
  split plane, an impedance reference) is the one case for `zones_block=true`.
- **Choose `search.grid_mm` first**: ≈ (smallest selected pad pitch) / 4. A 0.5 mm connector gives
  0.125 → 0.1. The default 0.25 is far too coarse for a fine-pitch escape. Record the value; every
  `geometry` verdict is relative to it.
- **Two-stage grid for ordinary escapes, never for a pair.** One pass at the first-pass grid over the
  batch, then a second at half that grid over **only** the ordinary nets that drew no copper.
  Fine-everywhere exhausts the budget and converts real failures into `budget` shapes (§E4).
- **Fine-pitch escapes.** `escape.allow_neckdown=null` (default) is first-pass auto and
  `true` is the same request; only `false` turns necking off. The plan records the `escape` it
  was asked for, so a different `neck_width_mm` is a different plan. With neckdown an
  axial escape along the pad is tried first. A refusal reports `neck_decision` with a reason. A
  pin field too narrow for the nominal width fails `failure_kind:"pin_field_width"` with
  `fitting_width_mm`, `clearance_for_nominal_mm` and a hint naming `add_local_clearance_rule`. For
  connector pin fields prefer that rule (a confirmed decision, never below the fab floor) over hand
  stubs or neckdown. The differential-pair escape profile is separate.
- **Fine grid alone does not fix a fine-pitch diff-pair escape** — it made one longer and via-heavier
  (§E8). Pair it with the pair profile's escape fields, or keep the pair on the special channel.
- **`route_too_long`** from `evaluate_pcb_route_quality` on an escape net is an escalation trigger:
  re-run it through the escape-neckdown / special path or the fine-grid retry.
- **Tools.** `plan_pcb_negotiated_routes` / `route_pcb_workspace_negotiated` for a batch;
  `plan_pcb_signal_route` / `route_pcb_workspace_signal` for one two-pad signal;
  `plan_pcb_multi_pad_route` / `route_pcb_workspace_net` for one multi-pad net.
- **Plane layers are reserved.** On inner layers KiCad types `power` (default four-layer: `In1.Cu`
  GND, `In2.Cu` power), omit `selected_layers` for ordinary signals; a batch of only power or only
  ground nets reaches its plane automatically (`layer_policy` in the result). An ordinary signal on
  a plane layer fails closed with `PlaneLayerReservedError`, and a poured plane accepts only its own
  zone's nets. A layer the fabrication profile calls a plane in prose but KiCad types `signal` is an
  ordinary layer; see `references/tool-semantics.md` "Plane layers and plane fan-out" for
  `plane_role`.
- **Power rails.** Routing consumes the validated `power_tree.v1`; it never infers source vs sink
  from net names. Route only exact KiCad nets; independent rails of the same voltage stay separate;
  every `forbidden_bridges` rule is a blocking connectivity condition; a missing power tree is an
  explicit unknown, not permission to merge or split rails. A rail (a net with a regulator
  `power_out` pin, or a rail name) still on `Default` is refused with `needs_power_budget` unless its
  width is in `rules.net_track_widths_mm`: run `plan_pcb_power_distribution` (margin through its
  `width_overrides_mm`) + `apply_pcb_power_distribution_rules(plan_id=…)` first (budget
  basis: pcb-generation step 5; contract: its `references/tool-semantics.md`). On a
  `mixed`/`plane` rail the plane layer's number is the pour's minimum neck
  (`per_layer[...].minimum_zone_neck_mm`), never a track width. Use default topology (read
  `topology_resolution.roots`): a rail is rooted at its power-tree source pin (a connector pin for
  a connector-fed rail) or single `power_out` pad. If a rail you expect rooted is listed in
  `euclidean_mst_nets`, pass its source in `source_pad_ids`; source pads apply only to the net that
  contains them, so a mixed rail + signal batch is fine. If `plan_pcb_power_distribution` warns
  `width_exceeds_pin_field`, first propose `add_local_clearance_rule` on that footprint, then a
  smaller justified current (`source_limit_tradeoff`); never hand-draw around it.
  Resize existing copper only with exact `update_track_width` operations.
- **Plane nets close through fan-out**: `plan_pcb_plane_fanout` → `fanout_pcb_workspace_plane_vias`
  per `plane_connected` net
  (`references/tool-semantics.md`); the routers refuse them with `plane_net_use_fanout`.
- **Incremental copper.** `copper_mode="incremental"` (default on negotiated, multi-pad and net
  routers) keeps existing same-net copper, routes only missing connections, and removes only
  `ripup_object_ids` / `ripup_nets`, never locked copper. `copper_mode="replace"` re-routes the whole
  net. Lock (`set_copper_locked`) only a designer fixture that even a replace must keep. Judge an
  incremental call by `new_segment_count` / `new_via_count`. Semantics:
  `references/tool-semantics.md` "Copper modes and locked copper".
- **Fine-pitch escapes.** When neighbouring pins both need escapes, route those nets in one call:
  negotiation shares the pin field between them.
- **Enclosures.** The router keeps a soft escape corridor at every
  unconnected pad and refuses a commit that seals a foreign pad. Such a failure is
  `failure_kind:"enclosure"` with `enclosed_pad` and `enclosing_net` (and top-level `enclosures`).
  Route the enclosed net first or with the enclosing one in the same batch, or move the part (rotate
  a level shifter so each side faces its own connector; move pull-ups onto the path they serve).
- **Vias.** Keep the default `allow_vias=true` / `layer="auto"`; disabling vias on a two-layer first
  pass is measured 18× slower for a worse result (§E3), and a runaway
  `metrics.history_resource_count` is the tell. If a schema still shows `False` / `"F.Cu"`, override
  it deliberately. Supply via geometry from project/netclass rules. `via_type="auto"` picks the
  legal class per transition; keep `through` unless the fabrication profile allows HDI. A two-layer
  board becomes four-layer only through `migrate_pcb_to_default_four_layer` (pcb-generation rule 1).
- **Audit `design_rules.sources` on every plan and apply receipt.** Width, clearance and via
  geometry resolve `explicit` → `project_netclass` → `builtin_default`. An unintended
  `builtin_default` means no `.kicad_pro` was found; its 0.8/0.4 via can pass DRC silently when
  `min_via_diameter` is lower.
- **Shape.** Ordinary routing is octilinear and clean-shape-first (`allow_diagonal=true` default),
  with a post-route re-clean pass; `metrics.non_octilinear_segments` must be 0 and a surviving
  90° corner fails `routing_style_gate`. The dense-array 45° escape staircase is still open work, so
  read a fine-pitch failure's escape direction before calling the net unroutable. Details:
  `references/tool-semantics.md`.
- **Routing scope.** Every global or negotiated plan carries `routing_scope`: `selected_net_count`
  covers only the batch, `deferred_nets` names plane, pair and unselected nets with the next-stage
  reason. `success=true` is still partial while `deferred_net_count > 0`.
- **Connectivity is decided by the apply receipt, never by the plan.** Count openings only from the
  apply's `validation.checks.connectivity` or the connectivity artifact's `pad_checks`; do not repeat
  `check_pcb_target_pad_connectivity` after a successful apply. For zone-carried nets the evidence is
  DRC `unconnected_items`. DRC outranks the per-pair checker; read `drc_cross_check` on every
  `report_pcb_open_connections` (`references/tool-semantics.md` "Connectivity truth").
- **Read the ratio against its denominator**: `routed_connection_count` vs
  `requested_connection_count`, and `net_count_with_topology` vs `net_count`.
- **Read `metrics.negotiation_stop_reason`** before drawing a conclusion from the iteration count:
  `converged`, `max_iterations`, `repeated_state`, or `stable_bottleneck` (the same net lost to the
  same blockers three times; read the top-level `stable_bottleneck` object for what to rip or
  displace). `corridor_guided=false` explains a short run with no history. A connection whose
  search exhausted the board against foreign copper that is still in place is not searched again
  in the same run; `metrics.proven_unroutable_reuse_count` counts those answers, and its failure
  evidence is that of the first, proving search.

### 4. Diagnose a failure and choose the repair

- **Visual-first precondition.** No coordinate read off an image enters a patch, plan or pose.
  Before any `add_track`, `move_*`, stub, rip-up or zone edit, run `read_pcb_region_slice` on the
  rendered `region_mm` and take every coordinate, alias and net from it. After the apply, re-render
  the same region and compare against the slice. Start from a picture: render the board once at low
  resolution to pick the region, then `render_pcb_region` on that rectangle with only the relevant
  layers. Treat slice continuations as next-hop evidence; expand a whole net, the full graph or a
  DRC transcript only when the repair depends on global topology.
- **Stop rule.** If a tool refuses something the render and slice show is geometrically legal (a
  blocked pair beside free space, a stub rejected by its own copper, a zero-blocker failure), that
  is a tool defect, not a design fact. Record the call and plan artifact. If the user authorized
  implementation fixes, fix and test the tool, then re-plan; otherwise report `unsupported`. Never
  mirror, hand-draw or hand-edit copper to bypass a planner refusal. The only sanctioned hand copper
  is a locked escape stub after `add_local_clearance_rule` and the router's neck both failed.
- Apply rule 1's `failure_kind` gate, then rule 2's ladder. Test the lattice first: failing points
  in a ≤0.5 mm-pitch escape with `grid_mm > pitch/4` mean halve the grid on those nets and re-run.
- **A `sealed` verdict is concluded only when all three gates pass**, on the connection's
  `primary_blockers` / `intersecting_objects`, every time (a wrong obstacle model once indexed copper
  7.7 mm away as closing a corridor, §E11):
  1. **Blocker distance.** No blocker track/via has `distance_from_centerline_mm` (copper edge to
     centreline) greater than the connection's `required_width_mm`.
  2. **Modeled extent.** `explain_pcb_obstacle` (with the failed route's arguments, including `net`)
     shows each blocker's keep-out as the true shape: a track reports `shape:"segment"` with
     `segment_mm` + `inflate_mm` (width/2 + required clearance + the probe's half width) inside
     `corridor_rect_mm`; `modelled:false` means not an obstacle to that net.
  3. **Render.** `render_pcb_region` shows the blocker copper on the corridor. Read layers off the
     legend colours; the magenta courtyard is the real F.CrtYd polygon (a placement question), the
     thin ring around each pad is its clearance (a width/clearance question). Use
     `annotate={"pads": true}` and `nets=[…]` to label pads and copper.
  If any gate fails, fix the cause (stale binary, changed hash, wrong width/clearance) and
  re-diagnose; **never rip up or displace on a false seal.**
- **For a geometry failure that needs a repair decision, call
  `explain_pcb_connection_spatial_context` first.** Read `verdict` (`pass`: the straight track
  is legal; `tight`: refused, but the blocker is off the corridor's middle; `sealed`: refused and
  the middle gap is narrower than required),
  `available_window_mm`, `primary_blockers`, and `placement_variable_hint` (true when a **foreign**
  footprint's envelope seals the channel; §E10). Do not choose displacement, rip-up or acceptance
  without it. Orient the window against the pin row (rule 1 escape direction).
- When several failing connections share a region after grid refinement, run
  `report_pcb_congestion_region` and follow operating rule 14.
- Read the apply receipt's `drc_delta` before any DRC report (operating rule 16).
- For a `track` / `via` blocker on your board, re-negotiate with its alias in `ripup_object_ids`.
- For a pad blocker, `plan_pcb_local_displacement` plans the move **and** the reroute of its
  incident nets (`reroute` options); `repair_pcb_workspace_local_displacement(plan_id,
  dry_run=false)` replays both atomically. Supply the full ordinary incident-net pad groups to the
  planner. It freezes locks/anchors, searches inside the trust region,
  removes incident copper by exact UUID and commits no partial move.
- When one move is not enough, `plan_pcb_placement_repair_loop` →
  `repair_pcb_workspace_placement_loop(plan_id)`. Read `stop_reason`, `best.round`, `rolled_back_rounds` and
  `memory`; an empty `operations` list means no round beat the start, and `cycle_detected` means
  placement is not the lever.
- Use `partial_ok=true` when a failed run should keep what it routed (operating rule 9).

### 5. Express project style

- To state style (fewer vias, tidier turns, shorter, edge distance, per-layer direction), read
  `pcb_routing_style_registry`, build a `style_profile.v1`, validate it with
  `compile_pcb_style_profile`, and pass it to the negotiated router or the repair loop. The profile
  owns `allow_vias`, `allow_diagonal` and `via_cost`; width, clearance, via geometry (`rules`), grid
  and budgets (`search`) stay explicit arguments.
- Style is stated, never searched: there is no `search_pcb_routing_strategy` and no automatic
  profile tuning.

### 6. Evaluate what was routed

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
  in `declared_pairs` (shape: `references/tool-semantics.md` "Declaring a pair for review"). For a
  pair routed as ordinary signals, the blocking criterion is length skew (> 5 mm is a blocking
  finding); a `gap_deviation` there is a declaration artifact.
- **Scan pad acid angles on the settled board** with `evaluate_pcb_acid_angles`, after open
  connections are repaired and before declaring the candidate routed. Two tracks leaving the same
  pad must meet at 45° or 135°, never 90°, never an acute V. Decide each violation by its `lever`:
  routing → stub-then-branch; displacement → re-topologize from another same-net pad, then feed it
  to `$pcb-displacement`; or accept and record. Fields and loop: `references/tool-semantics.md`
  "Acid angles".
- **Look at copper under connectors.** Routing under a connector body is allowed (solder mask
  covers it; the USB-C A/B row crossing is normal). `evaluate_pcb_route_quality`'s
  `connector_underbody` block (`should`, never blocking) lists what to look at: another net's
  component-side track under a connector, a surface-mount connector's own nets beyond its pad
  field (the rear of the shell), untented vias, and pairs that do not end there. Move it to another
  layer or out from under the body, or accept with a reason; footprint keepouts are already hard.
  Connectors come from the component roles; without them it reads `unchecked`.
- **Decide every footprint wrap.** `evaluate_pcb_route_quality` reports `footprint_wraps` by
  default: a net's track hugging a part at clearance over ≥ 1/3 of its outline and around a
  corner, i.e. the part blocks that net's path. The gate ignores it; you may not. Render
  `region_mm`, then in order: rotate a 2-pin/small part when `rotation_evidence.rotate_180_helps`;
  else nudge 1–3 neighbours via `$pcb-displacement`; remove `rip_tracks`, route `reconnect`; keep
  the change only if length and vias are no worse and DRC/connectivity stay clean, else restore
  and accept with a recorded reason. Loop: `references/tool-semantics.md` "Footprint wraps".

- **Same-net collinear overlap.** Every `add_track` commit already skips or trims copper that
  same-net, same-layer, collinear copper of at least its width covers (receipt: `skipped` /
  `trimmed` / `overlaps_narrower_copper` per operation). Copper that entered the board another
  way still double-counts length: run `evaluate_pcb_track_overlaps` before reading net lengths or
  tuning, and collapse what it reports with `cleanup_pcb_workspace_track_overlaps` (dry-run
  first; locked copper is untouched).

### 7. Zones and fill

- **Pour several zones in one mutation with `create_pcb_workspace_zones`.** One net and one
  `pad_connection` mode (`thermal`/`solid`/`none`/`thru_hole_only`/`auto`) per zone; a per-region
  solid/thermal split is several non-overlapping zones on one layer (shared edges are fine), and a
  net may own several such zones on one layer (a GND pour split around a MIPI corridor). `auto`
  classifies the net's pads and returns per-pad `auto_evidence`. Double-sided GND is **one** call with
  two entries (`F.Cu`, `B.Cu`), never two `create_pcb_workspace_gnd_zone` calls.
- **GND zones use the same `pad_connection` on every layer, and prefer `thermal`.** Mixed modes let a
  fine-pitch THT connector fragment the pour. A pour that still fragments into disconnected polygons
  is a red flag: resolve it through `pad_connection` / `min_thickness_mm`, and place any stitching
  via off-pad. A fragment the refill leaves is a counted `zone_fragment` open (`gate.
  zone_fragment_unconnected_count`); `drc_delta.zone_fragments` names its layer, bounds, pads and
  via count. Tie it to the net (plane fan-out of those pads, or a via in it); a refill never joins
  it.
- **Zone outlines are caller-supplied until `Edge.Cuts` exists**: on a pre-board candidate, or one
  with malformed/partial `Edge.Cuts`, pass `outline` on every create/update.
- **A fill is a snapshot.** Every track or via added afterwards leaves it stale
  (`detail.drc_delta.drc_phase: "intermediate"` on the apply). To judge a stale board without mutating it,
  `read_pcb_drc_report(refill_zones=true)` refills on a temp copy; that result is not recorded as the
  board's DRC evidence. Refill with **one** `update_pcb_workspace_zone(refill=true)` (or a `fill_zones`
  op) per checkpoint, never one call per layer (§E13). Compare each untouched zone's
  `filled_polygon_sha256` in `detail.zone_fill.zones[]` against the previous fill; equal hashes prove
  it unchanged.
- The final refill DRC (`drc_phase="final"`) is unfiltered and must have zero deferred findings.
  The DRC schedule is `../pcb-generation/references/tool-semantics.md` "DRC schedule".
- After fill, run `analyze_pcb_postfill` for filled-polygon membership, islands, neck estimates and
  sampled return-path evidence. **`served_pad_count` is not a connectivity ratio** (§E12);
  connectivity comes from DRC `unconnected_items`.
- `plan_pcb_stitching_vias` plans the vias plus a refill; `stitch_pcb_workspace_vias(plan_id)`
  (copper-order line 6) previews by default and its real apply refills.
- Repair only concrete DRC/unconnected failures or an explicit sourced special requirement
  (operating rule 10).

### 8. Hand off

Hand back to `$pcb-generation` with: the candidate path and hash; the applied patch receipts; the
routing plan artifact refs; the `style_profile.v1` used; the connectivity evidence for every selected
pad group; the `pcb_route_quality.v1` summary with its low/medium-confidence nets; the
`pcb_diff_pair_quality.v1` evidence when any pair was routed; the run ledger; any locked
designer fixtures and local clearance rules added; and, when anything is still open, `unrouted_connections` with each entry's `failure_kind`,
named `blockers`, and the repair they imply.

`pcb-generation` owns the round-trip, DRC and active-hash audit that closes the mutation, and the
`pcb-review` handoff. Do not report a routed candidate as verified.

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
