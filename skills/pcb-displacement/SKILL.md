---
name: pcb-displacement
description: Place and displace KiCad footprints for the kicad-auto project with the agent deciding every pose, using merged same-footprint pads, pad-to-pad distances ranked longest-first, and a final legal shortening pass that never overrides the agent's placement. Use when an agent needs to review or fix where footprints sit, understand which required connections are still far apart, merge duplicate same-net pads on one footprint, rotate/move components deliberately, or run the deterministic pad-distance refinement before routing.
---

# PCB Displacement

## Purpose

Own the placement stage: **the agent decides every pose; the program measures, legalizes and
shortens.** This is the inverse of a solver-first pipeline where a deterministic placer produces the
layout and the agent nudges it afterwards. That ordering was wrong — the solver has no access to
design intent, so its output needs more repair than a placement made deliberately in the first
place.

The workflow is deliberately decoupled. `pcb-generation` owns workspace entry, mutation
verification and publication; `$pcb-routing` owns every track, via and zone, including the footprint
moves a routing failure drives. This skill owns only where footprints sit and why, **before any
copper exists**. Invoke `$pcb-generation` for the workspace and everything after placement; invoke
this skill from inside it whenever placement is the actual question.

## Scope decision: this stage places front-side parts only

This stage never moves a part to B.Cu: its pose is `position` + `rotation_deg`, with no layer, and a
requirement that reads as "mount on the back" is `needs_user`, never a pose faked on the front.

A part whose back-side mounting is a fixed mechanical fact (a stacking board-to-board header under
the board) is set once before this stage with the workspace patch op `set_footprint_side`
(`$pcb-generation` tool semantics) and locked. It is then a fixed obstacle **for its own side
only**: the gate and the planners are side-aware, so front-side parts may use the area above it.
Only its drilled pads (through-hole or NPTH) reach the front side, and they are checked like KiCad's
`pth_inside_courtyard`. Its pads' escape and fan-out are checked on B.Cu.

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
and inspected directly at any time, and reading the board to cross-check a geometric number is
expected (see operating rule 3).

Use only this skill and its linked workflow/reference/schema documents, runtime-exposed MCP tool
descriptions and input schemas, capability registries, and documented CLI help/structured output.
If those public surfaces are missing or contradictory, stop and report the MCP/API/documentation
gap; do not fill it by reading implementation source. Inspect source only when the user explicitly
asks to debug, modify, or test that implementation, and do not treat unexposed behavior found there
as a workflow contract.

## Required references

- Read `references/tool-semantics.md` before calling displacement tools or interpreting their output.
- Read `references/concurrency.md` before delegating a read-only scope (operating rule 12).
- Read `../pcb-generation/SKILL.md` for workspace entry, freshness and publication rules. This
  skill never creates a workspace and never publishes.
- Read `../pcb-routing/SKILL.md` only to confirm a handoff boundary. Everything with incident copper
  is that skill's, including the routing-feedback repair operating rule 10 sends there.

## The three rules that define this stage

### 0. The placement gate is netclass-aware

The placement gate (`validate_pcb_placement`) and its fanout feasibility precheck accept a
`net_track_widths_mm` map (net name or code → width_mm; omitted: project netclass widths) so pads on wide-net / Power
netclasses get checked at their actual track width during placement:

- A Power-net pad at 0.5 mm track width gets a required escape band of
  `track_width + 2*clearance` (0.5 + 2*0.2 = 0.9 mm) instead of the signal-net default
  (0.25 + 2*0.2 = 0.65 mm).
- The placement gate naturally reserves a wider channel for the wide track to escape,
  catching the class of defect where a placement passes the signal-net gate but leaves
  no room for the Power class that will actually route there (the r3 C3.1↔J1-A4 class).
- `track_width_mm` (the scalar signal-net value) and `net_track_widths_mm` are both
  optional; widths default to the project's `.kicad_pro` netclasses, matching the routing
  sidecar behaviour.
- The gate includes `track_width_source` (in `fanout_feasibility`) to record which tier
  produced each width: `scalar`, `explicit`, `defaulted_to_clearance`, or `per_net`.

This is a placement-stage check: it reserves space *before* any copper exists, so a
placement that passes the netclass-aware gate is a placement that reserves the actual
channel every net needs.

The gate also reserves **routing corridors** for copper that does not exist yet and reports every
body that enters one (`corridor_intrusions`, summarised in `corridors_reserved`; each row names
the corridor, its nets and the shortfall; `routing_corridors` carries the polygons):

- `differential_pair`: the pair's path as the coarse corridor planner finds it at the current
  placement (`geometry: coarse_path`), two traces plus the copper gap wide. Movable parts that do
  not carry the pair do not bend the path: a part where the pair naturally runs is reported, not
  routed around. Without the sidecar, or when no path is found, the corridor is the straight band
  between the terminals (`geometry: straight_band`, `fallback_reason`). Pairs come from the
  workspace semantic handoff (`special_net_classification`) or from `declared_pairs`
  (`[{nets: [p, n], profile}]`; a profile's `coupled_regions` replace the path, its
  `escape_regions` add to it). **Blocking** when the intruder is movable: move it off the
  corridor, or move the pair's endpoints.
- `pin_field_escape` (outward fan of every fine-pitch row, both ends of a two-row field's channel)
  and `power_trunk` (a power-tree rail wider than the default track): **warnings**. Read them as
  "routing will need this space"; decide per part and keep the decision in the handoff.

`declared_pairs` is the complete declared set and is kept with the workspace
(`declared-pairs.json`): automatic layout and the shortening pass reserve the same pairs. Passing
it again replaces the set, `[]` clears it, and it goes stale (ignored, reported in
`corridors_reserved.declared_pairs`) when the workspace binds a different semantic handoff.

Parts that carry the corridor's nets (ESD, series parts, decoupling) are exempt. The layout
planners keep movable bodies out of blocking corridors on their own and treat warning corridors
as a soft cost (a detour worth about 2 mm per corridor), not a reject.

The same declared pairs get a **routability check** of their ends (`pair_routability` per pair,
`pair_routability_findings`, counted in `gate.pair_*_count`; informative, never blocking). A
coupled route keeps the P/N lane order and every 45-degree bend adds `0.828 * pitch` of skew, so
the ports alone decide: `pair_polarity_inverted` (the order holds only with 180 degrees more
turn), `pair_inherent_skew` (the net turn's skew exceeds the profile's `max_skew_mm`) and
`pair_intermediate_turns` (turning a part the pair passes through, such as an ESD array, removes
turning). Each finding lists `suggested_poses` (one footprint rotated by 90/180/270). Rotation
never changes the order of a one-sided port, so an inversion between two one-sided ports comes
with `suggested_action` (mirror or swap the pins, lane polarity inversion, or `order_kept_through`
a part whose pads the pair can bounce off) instead. Fix these at placement; the router fails the
same pair later.

A pad array of three or more rows (BGA/LGA style) is never judged for escape capacity. The gate
says so with a **blocking** `pin_field_escape_unchecked` field finding
(`escape_capacity_unchecked_count`, `not_checked: escape_capacity_of_3plus_row_pin_fields`).
Do not report `placement_ready` over it: stop as `needs_user` with the finding. Only after the
user accepts that footprint in chat, record it with `confirm_pcb_pin_field_escape(board_path,
reference, reason)`; never call it on your own judgement. The finding then stays in the gate,
non-blocking with `user_accepted` (`escape_capacity_unchecked_accepted_count`), and pcb-review
lists it as a residual risk. The acceptance is bound to the reference, library id and pad
geometry: a swapped footprint blocks again with `confirmation_invalidated`.

### 1. Same-net pads on one footprint are one terminal

A USB-C receptacle carries `USB_5V` on A4 and A9, `usb_p` on A6 and B6, and `CC1`/`CC2` on their
own pairs. A push button repeats both of its terminals. Those duplicates are joined by a short
trace on the footprint's own copper layer — free, local, and never a placement problem.

Treat each merged group as a **single terminal**:

- `report_pcb_pad_connection_distances` already reports the merge inline: `pad_bridging`, and
  `bridged_pads` on each terminal. The **compact** profile carries merge counts only;
  `owed_bridge_connections` appears under `response_profile="full"`.
  `pcb_generation_input.v1` carries
  the same merge: `netlist[].nodes` holds one node per terminal, `netlist[].bridged_nodes` holds the
  duplicates, and each pad in `component_blocks` carries `bridge_role` (`representative` or
  `bridged_duplicate`). `report_pcb_pad_bridge_groups` adds only the per-group audit fields.
- Reason about, rank, and move against the representative only. Do not treat a
  `bridged_duplicate` as an unconnected pad, do not count it as a second connection, and do not
  ask for a route between two members of one group.
- The bridge is **owed, not free of consequence**: the router still draws it. Keep
  `owed_bridge_connections` in the handoff so the routing stage knows the on-footprint copper is
  still to be drawn, and so escape-capacity planning sees the pads it will occupy.
- Pads of one net on *disjoint* copper layers are not merged. Joining those needs a via, which is
  a routing decision, not an on-footprint bridge.

### 2. Distance is the priority order

`report_pcb_pad_connection_distances` ranks every required pad-to-pad connection longest first,
after merging. Work that list top-down.

- A long connection is either a genuine constraint or a placement mistake. Either way it is worth
  attention. A short one almost never is, so do not spend a round on it.
- Ordering is signal nets by descending distance, then plane candidates (`GND`, rail names) also
  by descending distance. A plane candidate's length is expected to be large and is normally closed
  by a zone; do not treat it as a placement defect without an explicit reason.
- `long=true` marks a signal connection past the threshold. `summary.max_signal_distance_mm` and
  `summary.total_signal_distance_mm` are the two numbers to compare across rounds.
- Distance is measured between the nearest members of the two terminals, over a per-net Euclidean
  minimum spanning tree. It is a placement signal, not a routed length and not DRC proof.

### 3. The agent places; the program shortens what is left

Every pose — position and rotation, front side only — is the agent's decision, made from schematic intent,
datasheet layout requirements, mechanical constraints and the ranked distance list. Only when the
agent is satisfied does the deterministic pass run:

- `plan_pcb_pad_distance_refinement` / `refine_pcb_workspace_pad_distance` walk the ranked
  connections and try bounded, legal moves that shorten them.
- **The agent's placement is the baseline and the fallback.** A footprint moves only when a
  candidate pose is legal under the same collision, keepout, containment and hard-constraint checks
  initial placement enforces, *and* measurably shortens the ranked total, and no pad's escape ends
  worse than the agent left it (gate fan-out check and coarse pad escape deficit; a footprint held
  for that is in `frozen_footprints` as `pad_escape_regression`). Otherwise it stays
  exactly where the agent put it. `preserved_footprint_ids` being long is a success, not a failure.
- The pass never relaxes clearance, never moves a locked or anchored footprint, and never rips up
  copper. It refuses any footprint that already has incident copper: run it **before** routing.

## Power-tree placement boundary

Placement consumes power_tree.v1 when it is present in the semantic handoff. A same-voltage
decoupling capacitor is not automatically interchangeable with another capacitor: preserve the
declared provider/consumer rail and keep independent rails in separate service clusters. If the
power tree is missing, direction-unknown, or has unresolved exact-MPN binding, report the power
scope as blocked and do not invent a placement cluster from +3.3V or reference/value text.

## Displacement cost is proportional to connected tracks

When routing-feedback repair (`$pcb-routing`) or this stage must decide *which*
footprint to move/rotate, the collateral cost of a candidate pose is priced
proportional to the number of tracks attached to the footprint, as a soft
tie-break under routability and placement legality (never a hard constraint):

- **0 incident tracks → effectively free to move/rotate.** A footprint
  with no copper attached (a passive waiting for routing, an unconnected
  component) costs nothing to displace.
- **1 track → cheap.** A passive whose only signal terminal has one track and
  whose other terminal(s) sit on the GND/power pour is priced as if only the
  non-pour track counts: its pour end re-connects through the zone fill, so
  re-routing it is trivial.
- **N tracks → N× the collateral.** Heavily-connected components (a connector
  with ten fan-out tracks, a module with many nets) are the last resort.

The planner's `repair_cost` (per candidate, in the displacement plan) now
includes this term. Prefer displacing the zero-track / pour-connected cheap
component first; defer the heavily-connected one. A `displacement`-lever acid
angle (see `evaluate_pcb_acid_angles` / `$pcb-routing`) is a direct trigger for
this choice, and the cost model makes the cheap-to-move component the natural
target.  Only a `displacement`-lever violation reaches this stage: a
`routing`-lever acid angle is first re-routed to a legal 45/135 exit
(stub-then-branch -- one short stub out of the pad, branch off-pad), and a net
that can re-topologize is re-routed from another pad of the same label before
anything moves.  Read the violation's `severity` (`high` = acute fabrication V,
`medium` = right-angle house rule) to rank which violations justify a move.

## Operating rules

1. Never mutate the active board. Work only inside a `pcb-generation` workspace candidate.
2. Call `pcb_generation_capabilities(response_profile="compact")` and read
   `pad_distance_displacement` before planning. A missing capability is `unsupported`; do not fall
   back to hand-editing footprint coordinates.
3. **Verify before trusting any geometry that will dominate the layout.** Before an irreversible
   placement decision rests on an envelope dimension, a keepout, or the board outline, cross-check
   that number against a second independent source — the envelope polygons in the graph slice, the
   `F.CrtYd` geometry in the board or footprint file, the datasheet land pattern. A bounding box
   that disagrees noticeably with the component's body size is always a must-verify case, never a
   usable envelope. **The courtyard itself is one of the things to verify.** Imported libraries
   ship courtyards smaller than their own pads or silk (an FFC courtyard that stops 2.8 mm short of
   its mounting pads, a SOT-23-5 courtyard drawn on the pad box that leaves 0.25 mm of body out at
   each end). The tools therefore enforce the courtyard *plus* every pad, F.Fab body and silk
   outline that protrudes from it: read `placement_envelope.envelope_source`
   (`courtyard+pads+fab+silk`) and `diagnostics` (`courtyard_smaller_than_pads` / `_fab` / `_silk`
   with `max_protrusion_mm`, and `courtyard_hugs_pads`) before quoting a courtyard as a part's
   extent, and quote the enforced envelope, not the bare `F.CrtYd`. Report every such footprint as
   a library defect in the handoff. A `courtyard_hugs_pads` footprint with neither F.Fab nor silk
   has an envelope no larger than its pads; give it body room by hand (datasheet body size plus
   the assembler's 0.2 mm), because the gate cannot.
4. **A keepout constrains its own polygon and nothing else.** Rule 3 covers reading the wrong
   number; this covers extrapolating a correct one. A keepout, a courtyard or a body outline bounds
   only the area it encloses — its x-span is not a wall, and the region beside it is not a cavity.
   Before declaring any region too small to hold a footprint, write out that region's boundary edge
   by edge and name, for each edge, the object that creates it: a courtyard, a keepout polygon, an
   Edge.Cuts segment, a placed footprint's envelope. **An edge you cannot attribute to a named
   object does not exist**, and the region extends past it. Never describe such a region as a
   pocket, cavity, slot or channel unless all four sides have named owners; those words assert
   containment that the geometry usually does not have.
5. Read the ranked distance report **before** proposing any move, and again after every applied
   batch. A placement opinion that is not anchored to a measured connection is a guess.
6. **`intended` is a claim that needs its own evidence.** A measured distance justifies noticing a
   connection; it never justifies concluding the connection cannot be shorter. To mark one
   `intended`, name the specific object that blocks every shorter arrangement, with its geometry:
   "SW1's courtyard occupies x 24.1–30.1, y 18.0–24.0, and that is the only area within 5 mm of
   both terminals." A reason that names no object — "the pocket is too narrow", "there is no room
   on that side", "the module blocks it" — is a guess wearing a measurement, and fails rule 4's
   attribution test. If you cannot name the blocker, the connection is an open placement mistake,
   not an intended constraint.
7. **Measure a pose before you commit it.** `preview_pcb_placement(board_path, operations,
   clearance_mm)` projects the operations onto an in-memory board and returns the placement gate,
   the ranked pad distances and the resulting pad coordinates for that projection, without writing
   anything. Use it to decide; use `apply_pcb_placement_patch` to commit. Applying a batch in order
   to find out whether it was legal spends three patches on one decision, and hand-computing the
   clearance instead is forbidden by rule 4.
   A dry run is now projected too: `apply_pcb_placement_patch(dry_run=true,
   validate_placement_clearance_mm=…)` evaluates the board the patch **would** produce and labels
   the verdict `evaluated_on: "projected_post_patch"`. Read that label. A `placement_validation`
   carrying `status: "not_evaluated"` is exactly that — never read it as a pass.
   For `plan_pcb_pad_distance_refinement` the plan artifact is different: it is hash-bound and
   states the poses it will produce, so inspect it before applying and apply exactly that
   `plan_artifact.artifact_id` as `plan_id`.
8. Move footprints with the published move/rotate operations and exact UUID-backed object IDs.
   Reject missing, ambiguous, or locked targets. Once a mating connector's pose is final, lock it
   with `set_footprint_locked` so refinement freezes it (`references/tool-semantics.md` "Move").
9. Run the shortening pass last, once per placement round, and read `stop_reason`,
   `objective.improvement_mm`, `moved_footprints` and `frozen_footprints` before accepting it.
   `status="no_change"` means the agent's placement already stood; that is a valid, complete result.
10. Do not use this stage to fix a routing failure that already has copper. That is
    `$pcb-routing`'s routing-feedback repair (`plan_pcb_local_displacement`,
    `plan_pcb_joint_displacement`, `plan_pcb_placement_repair_loop`), which consumes
    `pcb_layout_feedback.v1` and rebuilds the incident-net closure in the same transaction as the
    move. The two are different stages; never substitute one for the other. The shortening pass
    enforces this from its side: it refuses any footprint that already has incident copper.
11. Hand back to `$pcb-generation`, which sequences `$pcb-routing` next and owns DRC, connectivity
    evidence and publication. Placement quality alone is never a release grant.
12. **Delegation.** Delegate a read-only scope to a fresh-context sub-agent when it will digest more
    than one plan artifact or DRC transcript; otherwise run it inline. If the host has no sub-agent
    launcher, run the scope serially without dropping any of it. Launcher specifics and the worker
    contract are in `references/concurrency.md`. **Never delegate a mutation, a freshness decision,
    or a confirmation**: one orchestrator owns the workspace.
13. **Place for routability, not just distance.** After each placement round, before the shortening
    pass, run `plan_pcb_global_routes` read-only on the candidate for the selected ordinary signal
    nets — one coarse plan per round, never per footprint move. Read `status`,
    `overflow_resource_feedback`, `pad_escape_deficit_analysis` and the congestion hotspots;
    attribute each hotspot to the footprint pose that creates it, then move toward open area or name
    it and judge it acceptable. The coarse planner is the cheap routability signal, and it is
    judgment, not DRC proof. Its `pad_escape_deficits` classify as **`source_envelope`** (the pad's
    own fine-pitch pin field limits the escape — the classic connector seal) or
    **`neighbor_envelope`** (a normal-pitch pad whose escape is blocked by a DIFFERENT footprint,
    named in `blocker_references`). A **`source_envelope` deficit** needs no coarse-plan action:
    cells around a connection's own pads always let it through (the detailed router owns the
    escape), and the placement gate's `pad_escape_closed` already covers that region. A
    **`neighbor_envelope` deficit is a placement defect**: cap 0 in every direction means a foreign
    envelope seals a normal-pitch pad's escape, which predicts an exact route failure downstream —
    act on it now (move the named blocker footprint, or change the deficit pad's pose), never carry
    it to routing. Fold in `validate_pcb_placement`'s `fanout_feasibility` under the step 4
    source-envelope rule. Reserve bounded negotiation
    (`plan_pcb_negotiated_routes`, small `time_budget_ms`) for comparing genuinely ambiguous poses
    under the same budget, comparison-only; a `failure_kind="budget"` result proves nothing about
    routability by itself but is still a valid comparative signal. Gate the shortening pass on
    congestion being acceptable: a placement that is compact but congestion-created is not
    `placement_ready`.

## Context Reset Between Workflow Steps

Authoritative state is `workspace.json`, the candidate board and the workspace artifacts on disk,
not this conversation. Between steps you may drop the accumulated history and re-derive. A
remembered distance number is not evidence; re-read the report.

Carry across a reset only these fields, verbatim: the requested scope; project root, workspace ID
and `workspace.json` path; the candidate hash; `path` + `sha256` for the refinement plan; open
confirmation IDs; and the placement round already consumed.

The distance report and the bridge groups have no `path`/`sha256` to carry: they are pure functions
of the board and are not persisted by their read tools. Carry the candidate hash and re-read them —
that is stronger evidence than a stale artifact reference, because a matching `board_hash` in the
fresh response proves the numbers describe the board you are actually holding.

## Workflow

### 1. Bind the workspace

- Take an existing `pcb-generation` workspace. Do not create one here; if none exists, invoke
  `$pcb-generation` for entry and return.
- Verify the candidate hash matches `workspace.json`. A changed hash is `stale`.
- Read `pcb_generation_capabilities` and confirm `pad_distance_displacement` is declared.

### 2. Read the ranked distances

- Call `report_pcb_pad_connection_distances`. Default to the bounded `max_connections`; request
  more only when the tail actually matters.
- The response carries the merge: `pad_bridging`, and `bridged_pads` on every terminal. Record those
  from here.
- **`owed_bridge_connections` is profile-dependent, and step 6 requires it.** The compact profile
  omits it. Get it exactly once, not once per round: either read the report with
  `response_profile="full"` on the round you hand off, or make the single
  `report_pcb_pad_bridge_groups` call then. That one call at handoff time is expected and is not
  the "normal path" use the tool warns about — what is forbidden is polling it every round for
  merge data the compact report already gives you, or calling it to audit
  `max_intra_footprint_span_mm` without an owed bridge long enough to be a routing cost.
- From here on, speak in terminals, not pads. If a report or a user request names a
  `bridged_duplicate`, resolve it to its representative before acting.
- Take the top entries and, for each, decide explicitly: **intended** or **a placement mistake**.
  `intended` is the claim that carries a burden of proof — under operating rule 6 it is only
  available when you can name the object that blocks every shorter arrangement and state its
  geometry. "Connector at the edge" is a valid reason because the edge is a named object;
  "no room there" is not a reason. Default to `placement mistake` when no blocker has a name.
- When digesting the report would span more than one artifact (rule 12), hand it to a read-only
  worker and keep only the decisions. Otherwise read it here.

### 3. Place deliberately

- For each connection judged a mistake, choose the pose that fixes it: move, or rotate to a
  different allowed rotation code. Poses are front-side only.
- Take **local pad geometry and `allowed_rotation_codes`** from `component_blocks` in
  `pcb_generation_input.v1`; do not invent a rotation the packet does not allow.
- Take the **envelope** from the graph slice: `placement_envelope.placed_geometry` polygons, read
  with `read_pcb_generation_graph_slice(projection="placement_envelope_compact")`. Those polygons
  are the courtyard plus any protruding pads and silk; `polygon_roles` names each one.
  Never use `dimensions` as an envelope — it is a bounding box, and under a non-convex courtyard
  (a module's antenna keepout) it overstates occupied area badly enough to invalidate the layout.
  `dimensions.bbox_fill_ratio` says how badly; anything well under 1.0 means read the polygons.
- `position` moves the footprint **origin**, which is frequently not the envelope centre. Offset by
  `envelope_offset_mm` from the slice. `rotate_footprint.rotation_deg` is an absolute angle, not a
  delta. See `references/tool-semantics.md` for both.
- Respect locked footprints, mechanical anchors, edge anchors, functional blocks and every hard
  relative constraint. A hard constraint outranks a shorter connection, always.
- A connector with access intent (a `connector_access` edge anchor in `placement-constraints.json`)
  keeps its compiled rotation and edge. Only its along-edge position may change. The patch tools
  refuse anything else, and you must never rotate one to shorten a connection. Before handing
  placement to routing, run `review_pcb_component_roles(board_path, component_roles_path)` with
  the handoff's `component_roles.json`. Every connector or antenna finding is a placement defect:
  the opening faces the wrong way, the connector is off its edge, the insertion zone is
  obstructed, or an onboard antenna does not face or reach its nearest edge. A vertical connector's
  board side is its opening: on the back side it opens `down`, so flip it with
  `set_footprint_side` only when its intent says `down` (and back for `up`).
- Apply through `apply_pcb_placement_patch`. Use the general `apply_pcb_workspace_patch` only when
  the same transaction must also carry copper.
- A dry run writes nothing (`applied: false`, `status: "dry_run_preview"`) and evaluates the
  projected board (operating rule 7: read `evaluated_on: "projected_post_patch"`). The real apply
  needs `dry_run=false`; check `applied: true` on its receipt.
- **Gate every applied batch, after the apply.** Pass `validate_placement_clearance_mm` to the real
  call, or run `validate_pcb_placement` separately on the resulting candidate. A clean DRC does not
  mean a legal placement: KiCad's `courtyards_overlap` only compares library courtyards, and an
  imported courtyard can exclude the pads or the body. `gate.passed` is the gate;
  `envelope_collisions[]` names the offending pairs. Never hand-compute clearances instead.
  A `pad_extension`, `fab_extension` or `silk_extension` finding is as blocking as a courtyard
  overlap even though `kicad_courtyard_overlap` is false: it is a part sitting on a pad or body,
  or silk printed over one, that the library courtyard forgot. Keep the default
  `include_silk_extent=true` unless the user accepts silk-overlap DRC warnings, and then pass
  `false` to the gate, preview and shortening pass alike. That acceptance never covers two parts
  whose bodies are closer than the assembler's minimum (0.2 mm at JLCPCB): pcb-review blocks that
  pair as `pcb.assembly.body_spacing` and its silk overlap with it.
  A non-dry apply that leaves the gate failing is reported, not rolled back — plan to fix forward.
- Re-read the distance report. Compare `summary.total_signal_distance_mm` and
  `summary.max_signal_distance_mm` against the previous round. Stop when the remaining long
  connections are all judged intended.

### 4. Check routability

- Run `plan_pcb_global_routes` read-only on the candidate for the selected ordinary signal nets —
  one call per round, not per footprint move. Read `status`, `overflow_resource_feedback`,
  `pad_escape_deficit_analysis` and the congestion hotspots; attribute each hotspot to the footprint
  pose that creates it.
- **Classify every `pad_escape_deficits` entry** from `pad_escape_deficit_analysis` (or by running
  the classification helper on the feedback the call returned): `source_envelope` = the pad's own
  fine-pitch (≤ 0.5 mm) pin field limits the escape; `neighbor_envelope` = a normal-pitch pad whose
  escape is blocked by a **different** footprint (the entry names it in `blocker_references`).
- **A connection with no coarse path fails the whole plan** (`status:"not_found"`): it is named in
  `failure_evidence` (`start_pad_id` / `end_pad_id`) and `layout_feedback.unreached_connections`,
  and the plan carries no `blocking_clusters`. Read that connection, not congestion.
- **Act on every `neighbor_envelope` deficit with capacity 0 in all directions.** It is a placement
  defect, not a routing carry-over: move the named blocking footprint toward open area (or change
  the deficit pad's footprint pose), then re-run the coarse plan. Confirm with
  `validate_pcb_placement(..., layout_feedback=<the coarse plan's layout_feedback>)` — the gate
  folds those deficits into blocking `pad_escape_closed` findings naming the blocker
  (`escape_capacity_blocked_count` / `escape_capacity_findings`).
- **Source-envelope escape findings do not block per pad.** `fanout_sealed` / `pad_escape_closed`
  findings classified `source_envelope` (the pad's own ≤0.5 mm pin field, alone or against the
  board edge) come back `blocking: false`; list their `pad_alias` values in the handoff as routing
  escape work. Their field is judged as a whole: a `pin_field_escape_capacity` finding
  (`fanout_feasibility.field_findings`) with `blocking: true` means the pads that must escape
  between two rows cannot get enough vias and end tracks at the project via floor -- move the part
  off the edge or change the via floor; it is never routing work. A foreign seal blocks as
  `pad_access_closed` (no escape at the minimum track width and no fan-out via site, blockers
  named); with an `access` it is informative. Every finding with `blocking: true` does block. The
  compact `placement_validation.fanout_sealed` lists them without a separate full read.
- **Via tiers.** Both checks run at the standard via, then at the profile's fine via
  (`via_tiers.fine`). A field or pad only the fine via opens passes with `via_tier: "fine"`, and
  `via_tier_assignment.fine_via_nets` lists its nets with pads and reasons. When
  `gate.fine_via_assignment_status` is `pending`, apply `via_tier_assignment.apply_op`
  (`assign_fine_vias {clearance_mm}` through `apply_pcb_workspace_patch`) before routing, without
  asking the user. The server enforces it: with a fine tier configured, every tool that plans
  vias on the candidate refuses with `fine_via_assignment_pending` (gate decided, rule not
  written) or `fine_via_assignment_unverified` (no gate verdict for the current placement and
  rules, e.g. after a move), and its `recovery_action` calls `apply_pcb_workspace_patch` with that op; apply it and plan again. A finding still closed
  with the fine via carries `user_decision_required` and `options` (smaller via at extra cost,
  different connector, placement change) and `fine_via` (`configured: false` when the profile
  has no fine tier). Stop and ask the user; try placement changes only as the options say, and
  never go below the fine via on your own.
- Seeding from a prior candidate's poses is allowed as round 0, never as the result. Still run the
  ranked distances, `plan_pcb_global_routes` and the gate, and re-derive orientation for every IC
  whose two sides serve different connectors (level shifter, bridge), and for every pull-up or
  decoupling column placed against the board edge.
- Adjust poses toward open area, or explicitly judge the remaining congestion acceptable with the
  hotspot named. Only then proceed to the shortening pass. A compact-but-congested placement is not
  `placement_ready`.

### 5. Run the legal shortening pass

- Call `plan_pcb_pad_distance_refinement` on the workspace candidate with the project clearance.
  Set `search.trust_region_mm` to the distance you are willing to let a footprint drift from your
  decision — small keeps intent, large finds more improvement.
- Leave `allow_rotation=false` unless you accept the program re-choosing orientation; rotation is
  usually an intent decision, not a distance decision.
- Leave `include_plane_nets=false` unless the board genuinely routes its rails point-to-point.
- Inspect the plan: `objective.improvement_mm`, `moved_footprints`, `preserved_footprint_ids`,
  `frozen_footprints` and `stop_reason`. A footprint frozen for `incident_copper_present` means
  routing already happened — stop and use the routing-feedback repair path instead.
- Apply with `refine_pcb_workspace_pad_distance(plan_id, dry_run=false)`, then compare
  `distance_report_before` and
  `distance_report_after`. Those two blocks ride the **full** profile; under `compact` the response
  omits them and you need a separate `report_pcb_pad_connection_distances` call to see the effect.
  Ask for `response_profile="full"` on this call if you want the comparison in one round trip.

### 6. Verify and hand off

- Require save/reopen/reparse round-trip, candidate object rebinding, and the active-board
  before/after hash.
- Placement gates: no exact envelope/keepout collision; all hard constraints legal with soft errors
  retained; containment either satisfied or explicitly `deferred_until_board_outline`. Evidence is
  a `validate_pcb_placement` response with `gate.passed=true` at the final candidate hash — use
  `scope="preboard"` before Edge.Cuts exists, which reports containment as skipped rather than
  failing it. A user-locked footprint past the outline, and a collision between two user-locked
  footprints, are reported with `blocking: false` (`informative_reason` `user_locked` /
  `both_user_locked`; `gate.locked_outside_outline_count`, `locked_envelope_collision_count`):
  placement cannot move them, so they never shut the gate.
- Without an outline, check `check_pcb_board_outline_intent` before handing off. When the user
  set a maximum size (`max_envelope`), `suggestion.verdict` must not be
  `outline_exceeds_max_envelope`. A placement whose content plus edge margin overflows the limit
  is not `placement_ready`. Compact it, or report the overflow to the user.
- Before routing, `unconnected_net_count` and full DRC are `deferred` or `informative`, not
  placement failures.
- List the warning corridor intrusions (`pin_field_escape`, `power_trunk`) you accepted, and any
  `pin_field_escape_unchecked` finding with the user's decision (the `user_accepted`
  confirmation id), in the handoff.
- Hand back to `$pcb-generation` with: the candidate path and hash, the final distance report's
  `summary` and its `board_hash`, `owed_bridge_connections`, the refinement plan path and hash, the
  `validate_pcb_placement` gate result, the `source_envelope` pad aliases handed to routing as
  escape work, and every connection still long together with the reason it is intended — each
  reason naming its blocking object per operating rule 6.
- `owed_bridge_connections` comes from the one full-profile read or bridge-group call step 2 budgets
  for. If it is absent because every round used the compact profile, make that call now; do not hand
  off a bridge count in its place.

## Status semantics

- `placement_ready`: the ranked connections are either short or explicitly judged intended, the
  routability check has run and congestion is acceptable or explicitly judged acceptable, and the
  shortening pass has run. Remaining `source_envelope` escape findings are allowed and listed. Not
  a release grant and not a routing result.
- `no_change`: the shortening pass found no legal improving move. The agent's placement stands.
- `blocked`: a hard constraint, lock, or stale hash prevents the requested placement.
- `stale`: the candidate hash changed; re-read and replan.
- `unsupported`: the required displacement capability is absent.
- `needs_user`: a locked or high-risk placement decision requires confirmation.

Never report `placement_ready` as `release_ready`. Release is decided only by a published
`pcb_review.v1`.
