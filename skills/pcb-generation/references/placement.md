# Placement: where footprints sit

Read this when the workflow reaches placement (SKILL step 4). **The agent decides every pose; the
program measures, legalizes and shortens.** This stage owns only where footprints sit and why,
before any copper exists. Moves a routing failure drives are `routing.md`'s; a bulk solver starting
arrangement (`plan_pcb_initial_layout`, `layout_pcb_workspace`) is `placement-entry.md`.

## Scope decision: this stage places front-side parts only

This stage never moves a part to B.Cu: its pose is `position` + `rotation_deg`, with no layer, and a
requirement that reads as "mount on the back" is `needs_user`, never a pose faked on the front.

A part whose back-side mounting is a fixed mechanical fact (a stacking board-to-board header under
the board) is set once before this stage with the workspace patch op `set_footprint_side`
(`tool-semantics.md`) and locked. It is then a fixed obstacle **for its own side
only**: front-side parts may use the area above it. Only its drilled pads (through-hole or NPTH)
reach the front side, checked like KiCad's `pth_inside_courtyard`; its pads' escape and fan-out are
checked on B.Cu.

## References

- `placement-tool-semantics.md`: response fields of the gate (§The placement gate, §What the
  envelope is), the distance report (§Measure), the shortening plan (§Shorten), dry runs and preview
  (§Move), pose math (§Pose semantics), `mirror_pair` (§Symmetric pairs) and the placement packet
  (§Placement packet fields). Read the section when you interpret that output.
- `concurrency.md` "Default parallel scopes" (placement): when you delegate a read-only scope.

## The rules that define placement

### 0. The placement gate reserves what routing will need

`validate_pcb_placement` checks pad escape at each net's real track width (`net_track_widths_mm`;
omitted, the project netclass widths) and reserves routing corridors for copper that does not exist
yet (`corridor_intrusions`, `corridors_reserved`, polygons in `routing_corridors`). Parts that carry
the corridor's nets (ESD, series parts, decoupling) are exempt. The layout planners keep movable
bodies out of blocking corridors and treat warning corridors as a soft cost (about a 2 mm detour
each), not a reject.

- `differential_pair` corridor intrusion by a movable part is **blocking**: move the intruder off
  the corridor, or move the pair's endpoints.
- `pin_field_escape`, `power_trunk` and `signal_path` intrusions are **warnings**: routing will
  need that space. A `signal_path` trunk is a declared clock/high-speed/data path's
  driver-to-receiver band along the coarse planner's path (`geometry`); a pull-up belongs beside
  a trunk, never on one, its own included.
  Decide per part and keep the decision in the handoff.
- `declared_pairs` is the complete declared set, kept with the workspace (`declared-pairs.json`):
  passing it again replaces the set, `[]` clears it.
- Pair routability findings (`pair_polarity_inverted`, `pair_inherent_skew`,
  `pair_intermediate_turns`; informative) are fixed at placement, with the finding's
  `suggested_poses` or, for an inversion between one-sided ports, its `suggested_action`. The
  router fails the same pair later. A part the pair passes through (ESD array) never fixes an
  inversion by turning; when the ends are a mirror, keep the order with one layer crossing:
  `suggested_crossing` names the net that stays on its layer, the one that hops, and the shift of
  the far part: one net straight while the other's diagonal stays within half of the pair's
  `skew_limit_mm` (its `skew.timing` budget as a length), else the far port centred on the near one (an X with no inherent skew).
- A pad array of three or more rows yields a **blocking** `pin_field_escape_unchecked` finding. Do
  not report `placement_ready` over it: stop as `needs_user` with the finding. Only after the user
  accepts that footprint in chat, record it with `confirm_pcb_pin_field_escape(board_path,
  reference, reason)`; never call it on your own judgement. A swapped footprint blocks again
  (`confirmation_invalidated`). Only an explicit user instruction to use fine vias authorizes
  `confirm_pcb_fine_via_use`. Quote their words verbatim. An election cannot clear a blocked field.

### 1. Same-net pads on one footprint are one terminal

Same-net pads of one footprint on a shared copper layer (USB-C `USB_5V` on A4 and A9, both sides of
a push button) are joined by on-footprint copper and are one **terminal**:

- `report_pcb_pad_connection_distances` reports the merge (`pad_bridging`; bridged pads per terminal
  under `positions`/`full`). `pcb_generation_input.v2` carries the same merge
  (placement-tool-semantics.md §Placement packet fields).
- Reason about, rank, and move against the representative only. Do not treat a
  `bridged_duplicate` as an unconnected pad, do not count it as a second connection, and do not
  ask for a route between two members of one group.
- The bridge is **owed**: the router still draws it, so `owed_bridge_connections` goes into the
  handoff (step 6).
- Pads of one net on *disjoint* copper layers are not merged: joining them needs a via, which is a
  routing decision.

### 2. Distance is the priority order

`report_pcb_pad_connection_distances` ranks every required connection longest first, after merging:
signal nets by descending distance, then plane candidates (`GND`, rails). Work the list top-down.

- A long connection is either a genuine constraint or a placement mistake; a short one almost never
  deserves a round.
- A plane candidate's length is normally closed by a zone; do not treat it as a placement defect
  without an explicit reason.
- `summary.max_signal_distance_mm` and `summary.total_signal_distance_mm` are the two numbers to
  compare across rounds.
- Distance is between the nearest members of two terminals over a per-net Euclidean minimum
  spanning tree: a placement signal, not a routed length and not DRC proof.

### 3. The agent places; the program shortens what is left

Every pose (position and rotation, front side only) is the agent's decision, made from schematic
intent, datasheet layout requirements, mechanical constraints and the ranked list. Only then does
`plan_pcb_pad_distance_refinement` / `refine_pcb_workspace_pad_distance` try bounded legal moves.
The agent's placement is the baseline and the fallback: `preserved_footprint_ids` being long is a
success. The pass never relaxes clearance, never moves a locked or anchored footprint, never rips up
copper and refuses any footprint with incident copper: run it **before** routing.

## Power-tree placement boundary

Placement consumes power_tree.v1 when it is present in the semantic handoff. A same-voltage
decoupling capacitor is not automatically interchangeable with another capacitor: preserve the
declared provider/consumer rail and keep independent rails in separate service clusters. If the
power tree is missing, direction-unknown, or has unresolved exact-MPN binding, report the power
scope as blocked and do not invent a placement cluster from +3.3V or reference/value text.

## Displacement cost is proportional to connected tracks

When choosing *which* footprint to move, price a candidate's collateral by its incident tracks, as a
soft tie-break under routability and legality (never a hard constraint): 0 tracks is free; a
passive whose other terminal sits on a pour counts only its non-pour track; N tracks is N times the
cost, so heavily connected parts are the last resort. The routing-feedback planners' `repair_cost`
includes this term. Only a `displacement`-lever acid angle (`evaluate_pcb_acid_angles`) reaches this
stage, after `routing.md` has tried the re-route; rank such violations by `severity` (`high` =
acute fabrication V, `medium` = right-angle house rule).

## Placement rules

1. Verify the candidate hash matches `workspace.json` before planning. A changed hash is `stale`.
2. Read `pad_distance_displacement` in `pcb_generation_capabilities` before planning. A missing capability is `unsupported`; do not fall
   back to hand-editing footprint coordinates.
3. **Verify before trusting any geometry that will dominate the layout.** Before an irreversible
   decision rests on an envelope dimension, a keepout or the board outline, cross-check it against a
   second independent source: the envelope polygons in the graph slice, the `F.CrtYd` geometry in
   the board or footprint file, the datasheet land pattern. A bounding box that disagrees noticeably
   with the body size is always must-verify. **The courtyard itself is one of the things to
   verify**: imported libraries ship courtyards smaller than their own pads, body or silk. The tools
   enforce the courtyard plus every protruding pad, F.Fab body and silk outline; read
   `placement_envelope.envelope_source` and `diagnostics` and quote the enforced envelope, not the
   bare `F.CrtYd`. Report every such footprint as a library defect in the handoff. A
   `courtyard_hugs_pads` footprint with neither F.Fab nor silk has an envelope no larger than its
   pads; give it body room by hand (datasheet body size plus the assembler's 0.2 mm).
4. **A keepout constrains its own polygon and nothing else.** A keepout, courtyard or body outline
   bounds only the area it encloses: its x-span is not a wall, and the region beside it is not a
   cavity. Before declaring any region too small for a footprint, write out its boundary edge by
   edge and name, for each edge, the object that creates it (a courtyard, a keepout polygon, an
   Edge.Cuts segment, a placed footprint's envelope). **An edge you cannot attribute to a named
   object does not exist**, and the region extends past it. Never call a region a pocket, cavity,
   slot or channel unless all four sides have named owners.
5. Read the ranked distance report **before** proposing any move, and again after every applied
   batch. A placement opinion not anchored to a measured connection is a guess.
6. **`intended` is a claim that needs its own evidence.** To mark a connection `intended`, name the
   specific object that blocks every shorter arrangement, with its geometry ("SW1's courtyard
   occupies x 24.1–30.1, y 18.0–24.0, and that is the only area within 5 mm of both terminals"). A
   reason that names no object ("no room on that side", "the module blocks it") fails placement rule 4; the
   connection is then an open placement mistake.
7. **Measure a pose before you commit it** with `preview_pcb_placement`; commit with
   `apply_pcb_placement_patch`. Never apply batches to find out whether they were legal, and never
   hand-compute clearance. For the shortening pass, inspect the hash-bound plan and apply exactly
   that `plan.plan_id`.
8. Move footprints with the published placement operations bound to an exact target (`kicad_uuid`
   or `reference`). Reject missing, ambiguous, or locked targets. Once a mating connector's pose is
   final, lock it with `set_footprint_locked` so refinement freezes it.
9. Run the shortening pass last, once per placement round (step 5). `status="no_change"` means the
   agent's placement already stood; that is a valid, complete result.
10. Do not use this stage to fix a routing failure that already has copper. That is the
    routing-feedback repair of `routing.md` (`plan_pcb_local_displacement`,
    `plan_pcb_joint_displacement`, `plan_pcb_placement_repair_loop`), which rebuilds the
    incident-net closure in the same transaction as the move. Never substitute one for the other.
11. Placement quality alone is never a release grant; copper starts only after `placement_ready`
    (SKILL step 4).
12. **Delegation** follows SKILL operating rule 10.
13. **Place for routability, not just distance.** Run step 4 every round before the shortening pass.
    A placement that is compact but congestion-created is not `placement_ready`.

## Workflow

### 1. Bind the workspace

- Verify the candidate hash and the capability (placement rules 1–2).

### 2. Read the ranked distances

- Call `report_pcb_pad_connection_distances` with the bounded default `max_connections`; request
  more only when the tail matters.
- From here on, speak in terminals, not pads. If a report or a user request names a
  `bridged_duplicate`, resolve it to its representative before acting.
- **`owed_bridge_connections` is required at handoff (step 6) and the compact profile omits it.**
  Get it exactly once: one `response_profile="full"` read on the handoff round, or one
  `report_pcb_pad_bridge_groups` call then. Never poll the bridge tool every round for merge data
  the report already gives, and call it for a `max_intra_footprint_span_mm` audit only when an owed
  bridge is long enough to be a routing cost.
- Take the top entries and decide each explicitly: **intended** or **a placement mistake**.
  `intended` carries the burden of proof (placement rule 6): "connector at the edge" is a valid
  reason because the edge is a named object; "no room there" is not. Default to placement mistake.

### 3. Place deliberately

- For each mistake, choose the pose that fixes it: move, or rotate to an allowed rotation. Take
  **local pad geometry and `allowed_rotation_codes`** from `component_blocks` in
  `pcb_generation_input.v2`; do not invent a rotation the packet does not allow.
- Take the **envelope** from `read_pcb_generation_graph_slice(projection="placement_envelope_compact")`
  (`placement_envelope.placed_geometry` polygons). Never use `dimensions` as an envelope: it is a
  bounding box, and a `dimensions.bbox_fill_ratio` below about 0.9 means read the polygons.
- `position` moves the footprint **origin**, which is frequently not the envelope centre: offset by
  `envelope_offset_mm` (placement-tool-semantics.md §Pose semantics). `rotation_deg` is absolute.
- Respect locked footprints, mechanical anchors, edge anchors, functional blocks and every hard
  relative constraint. A hard constraint outranks a shorter connection, always.
- A connector with access intent (a `connector_access` edge anchor in `placement-constraints.json`)
  keeps its compiled rotation and edge; only its along-edge position may change (the patch tools
  refuse anything else), and you must never
  rotate one to shorten a connection. Before handing placement to routing, run
  `review_pcb_component_roles(board_path, component_roles_path)` with the handoff's
  `component_roles.json`: every connector or antenna finding is a placement defect. A vertical
  connector's board side is its opening: on the back side it opens `down`, so flip it with
  `set_footprint_side` only when its intent says `down` (and back for `up`).
- Apply through `apply_pcb_placement_patch`; use `apply_pcb_workspace_patch` only when the same
  transaction must also carry copper; apply and check it as SKILL rule 5 says. A `placement_validation` with
  `status: "not_requested"` is never a pass.
- **Gate every applied batch, after the apply**: pass `validate_placement_clearance_mm` to the real
  call, or run `validate_pcb_placement` on the resulting candidate. A clean DRC does not mean a
  legal placement. `gate.passed` is the gate; `envelope_collisions[]` names the pairs. A
  `pad_extension`, `fab_extension` or `silk_extension` finding blocks exactly like a courtyard
  overlap. A failing gate after a real apply is reported, not rolled back: fix forward.
- Keep `include_silk_extent=true` unless the user accepts silk-overlap DRC warnings; then pass
  `false` to the gate, preview and shortening pass alike, or the pass can propose a pose the gate
  rejects. That acceptance never covers two bodies closer than the assembler's minimum (0.2 mm at
  JLCPCB): pcb-review blocks that pair as `pcb.assembly.body_spacing`.
- Re-read the distance report and compare the two summary totals with the previous round. Stop when
  the remaining long connections are all judged intended.

### 4. Check routability

- Read `lane_order_crossing` before routing pairs or matched bus lanes. Project each lane's end
  pads (pair midpoint or single pad) onto the same leftward axis looking from centroid A to B.
  Inversions count the minimum direct single-layer crossings; far-side escapes are outside this
  model. Lanes outside a longest common subsequence form a minimum hopping set. Prefer an allowed
  pose that removes the crossing. Otherwise choose the hopping lanes, give every lane in their
  match group the same via count, and plan the return vias.

- Run `plan_pcb_global_routes` read-only on the candidate for the selected ordinary signal nets,
  one call per round, never per footprint move. Read `status`, `overflow_resource_feedback`,
  `pad_escape_deficit_analysis` and the congestion hotspots; attribute each hotspot to the footprint
  pose that creates it. It is the cheap routability signal: judgment, not DRC proof.
- **Classify every `pad_escape_deficits` entry**: `source_envelope` = the pad's own fine-pitch
  (≤ 0.5 mm) pin field limits the escape; `neighbor_envelope` = a normal-pitch pad blocked by a
  **different** footprint, named in `blocker_references`.
- **A connection with no coarse path fails the whole plan** (`status:"not_found"`): it is named in
  `failure_evidence` (`start_pad_id` / `end_pad_id`) and `layout_feedback.unreached_connections`,
  with no `blocking_clusters`. Read that connection, not congestion.
- **Act on every `neighbor_envelope` deficit with capacity 0 in all directions.** It is a placement
  defect, never a routing carry-over: move the named blocker toward open area (or change the deficit
  pad's footprint pose), re-run the coarse plan, and confirm with
  `validate_pcb_placement(..., layout_feedback=<the coarse plan's layout_feedback>)`.
- **Source-envelope escape findings do not block per pad.** `fanout_sealed` / `pad_escape_closed`
  findings classified `source_envelope` come back `blocking: false`; list their `pad_alias` values
  in the handoff as routing escape work. Their field is judged as a whole: a
  `pin_field_escape_capacity` finding (`fanout_feasibility.field_findings`) with `blocking: true`
  means the pads that must escape between two rows cannot get enough vias and end tracks at the
  project via floor; move the part off the edge or change the via floor, it is never routing work.
  A foreign seal blocks as `pad_access_closed` (no escape at the minimum track width and no fan-out
  via site); with an `access` it is informative. Every finding with `blocking: true` does block;
  the compact `placement_validation.fanout_sealed` lists them without a separate full read.
- **Via tiers.** Both checks run at the standard via, then at the profile's fine via
  (`via_tiers.fine`). A field or pad only the fine via opens passes with `via_tier: "fine"`, and
  `via_tier_assignment.fine_via_nets` combines gate-required nets with user elections. After
  explicit chat approval, call `confirm_pcb_fine_via_use` with the footprint reference or net list
  and the verbatim reason, then apply its `apply_operation`. When `gate.fine_via_assignment_status` is
  `pending`, apply `via_tier_assignment.apply_op` (`assign_fine_vias {clearance_mm}` through
  `apply_pcb_workspace_patch`) before routing, without asking the user; via-planning tools refuse
  until it is written (`fine_via_assignment_pending` / `_unverified`, follow the `recovery_action`).
  A finding still closed with the fine via carries `user_decision_required`, `options` and
  `fine_via` (`configured: false` when the profile has no fine tier): stop and
  ask the user, try placement changes only as the options say, and never go below the fine via on
  your own.
- Use bounded negotiation (`plan_pcb_negotiated_routes`, small `time_budget_ms`) only to compare
  genuinely ambiguous poses under the same budget; a `failure_kind="budget"` result proves nothing
  about routability alone but is still a valid comparative signal.
- Seeding from a prior candidate's poses is allowed as round 0, never as the result. Still run the
  ranked distances, the coarse plan and the gate, and re-derive orientation for every IC whose two
  sides serve different connectors (level shifter, bridge), and for every pull-up or decoupling
  column placed against the board edge.
- Move poses toward open area, or explicitly judge the remaining congestion acceptable with the
  hotspot named. Only then run the shortening pass.

### 5. Run the legal shortening pass

- Call `plan_pcb_pad_distance_refinement` on the workspace candidate with the project clearance
  (from the project netclass, never invented). `search.trust_region_mm` is how far a footprint may
  drift from your decision: small keeps intent, large finds more improvement.
- Leave `allow_rotation=false` unless you accept the program re-choosing orientation, and
  `include_plane_nets=false` unless the board genuinely routes its rails point-to-point.
- Inspect `objective.improvement_mm`, `moved_footprints`, `preserved_footprint_ids`,
  `frozen_footprints` and `stop_reason`. A footprint frozen for `incident_copper_present` means
  routing already happened: stop and use the routing-feedback repair path.
- Apply with `refine_pcb_workspace_pad_distance(plan_id, dry_run=false)` and compare
  `detail.distance_report_before` with `detail.distance_report_after`.

### 6. Verify and hand off

- Require save/reopen/reparse round-trip, candidate object rebinding, and the active-board
  before/after hash.
- Placement gates: no exact envelope/keepout collision; all hard constraints legal with soft errors
  retained; containment either satisfied or explicitly `deferred_until_board_outline`. Evidence is
  a `validate_pcb_placement` response with `gate.passed=true` at the final candidate hash; use
  `scope="preboard"` before Edge.Cuts exists. User-locked footprints past the outline or colliding
  with each other are reported `blocking: false` (`informative_reason` `user_locked` /
  `both_user_locked`; `gate.locked_outside_outline_count`, `locked_envelope_collision_count`) and
  never shut the gate.
- Without an outline, check `check_pcb_board_outline_intent` before handing off. When the user set
  a maximum size (`max_envelope`), `suggestion.verdict` must not be `outline_exceeds_max_envelope`:
  compact the placement or report the overflow to the user.
- Before routing, `unconnected_net_count` and full DRC are `deferred` or `informative`, not
  placement failures.
- The placement result SKILL step 5 consumes: the candidate path and hash, the final distance report's
  `summary` and `board_hash`, `owed_bridge_connections` (the list from step 2, never a count in its
  place), the refinement plan path and hash, the `validate_pcb_placement` gate result, the
  `source_envelope` pad aliases handed to routing as escape work, the warning corridor intrusions
  you accepted, any `pin_field_escape_unchecked` finding with the user's decision (the
  `user_accepted` confirmation id), library-defect footprints (placement rule 3), and every connection still
  long with its intended reason naming its blocking object (placement rule 6).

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
