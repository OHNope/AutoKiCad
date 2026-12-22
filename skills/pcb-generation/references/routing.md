# Routing: the copper stage

Read this when the workflow reaches copper (SKILL step 5) or a review sends a copper repair back.
**The agent decides every track, arc and via.** No tool searches for a path: you read the board,
choose the path, layer, width and via sites yourself, and write them with
`apply_pcb_workspace_patch`. The tools tell you what is on the board, what a piece of copper would
violate, and what is joined after the write. This stage also owns every footprint move that routing
forces.

## The loop

1. **Read** the region: render it, then read its objects and coordinates (step 3).
2. **Decide** the paths for a whole batch of connections, including the order in which they claim
   space. Any method is yours: by eye from the render, by arithmetic on pad pitches, or with a
   throwaway script over the coordinates you read. The board judges the result, not the method.
3. **Preview** the batch with `must_join` naming every pad pair it has to connect. A preview takes
   about a second and changes nothing. Read `detail.copper` and fix the operations it names.
4. **Commit** the same operations once `detail.copper.clear` is true.
5. **Look** at the region again and move on.

A commit runs KiCad DRC on the whole board, which takes tens of seconds on a finished board; a
preview does not. So **write many connections per commit** and iterate on previews. One commit per
track turns a 100-connection board into an hour of waiting. A batch of one functional area or one
bus is a good size: large enough to share the DRC run, small enough that you can still see which
operation a finding names.

## References (read the section when the step needs it)

- `routing-tool-semantics.md` — cross-tool semantics, by section: the copper write and its checks,
  apply outcomes and the DRC gate, removing and locking copper, sealed pads, thermal spokes, local
  clearance rules, via tiers, netclass rules, planes, impedance geometry, connectivity truth,
  obstacles and congestion, style and quality, pair review, acid angles, connectors, footprint
  wraps, zones, unsupported boundary.
- `concurrency.md` — read-only scopes a sub-agent can take, the dispatch block every routing worker
  prompt carries, and the run record.
- Schemas under `../../../docs/contracts/pcb-generation/schemas/` when interpreting an artifact:
  `pcb_route_quality.v1`, `pcb_diff_pair_quality.v1`, `style_profile.v1`,
  `special_routing_profile.v1`, `.v2`.

## Routing rules

1. Verify the candidate hash matches `workspace.json` before deciding geometry. A changed hash is
   `stale`: read the region again.
2. Stay within the selected nets. Every other net's copper is an obstacle unless you decide to move
   it, and then its reconnection belongs to the same patch.
3. **No coordinate comes from an image.** Take every coordinate, alias, width and net from
   `read_pcb_region_slice`, a graph slice or arithmetic on them. The render shows where to look and
   whether the result is what you meant.
4. **Never leave a net worse than you found it.** A patch that removes copper also adds what
   replaces it. A commit is refused when a pad pair of a net it adds copper to was joined before and
   is open after; for a net you only remove from, compare its opens yourself.
5. **Name what must connect.** Put every pad pair the batch is meant to join in `must_join`.
   Without it, a track that stops short of its pad is legal copper and commits. A plane-carried
   connection joins only through filled copper: end that patch with `fill_zones`.
6. **Hard rules are the project's, not yours.** Width, clearance, via geometry, edge distance and
   hole spacing come from `read_pcb_design_rules`. Narrower copper than the netclass width is a
   deliberate neck: keep it short, at a pin that does not take the full width, never below Board
   Setup `min_track_width`, and record it. Relaxing a rule needs a confirmed decision
   (`add_local_clearance_rule`, `set_netclass_fields`).
7. Draw at 0, 45 or 90 degrees with 45-degree corners. A right-angle or acute corner fails the style
   gate of `check_pcb_workspace`.
8. Use exact aliases or UUIDs for every removal. Never remove locked copper: a lock is a designer's
   decision.
9. **A tool that contradicts the picture is a tool defect, not a design fact.** If a check refuses
   something the render and slice show is legal, look at the obstacle it names
   (`explain_pcb_obstacle`), record the call, and report it. Do not work around it by relaxing a rule.
10. Do not restart routing to chase a cosmetic zone island, neck, thermal or inferred return-path
    preference. After fill, handle DRC failures, explicit unconnected results and sourced
    requirements.
11. Do not call an autorouter (Freerouting, KiCadRoutingTools or another) for candidates.
12. **Delegation** follows SKILL operating rule 10. Every routing dispatch prompt carries the block
    in `concurrency.md` verbatim.
13. A DRC verdict you already hold is not re-read: every commit returns its DRC delta in its
    `detail_artifact`. Call `read_pcb_drc_report` for the full unconnected-items list or for a board
    no mutation of yours produced. Never shell out to `kicad-cli` or parse a `.rpt`.
14. Routed copper alone is never a release grant; verification and review are SKILL steps 6–7.

## Before the first copper

- **Bind the scope.** Confirm routing is open. The pre-board placement exception is placement-only;
  routing such a workspace needs the full `sch-review` gate first. It may then run without
  `Edge.Cuts`: keep the copper near the parts, because the outline comes later. Record whether
  placement is movable: read the project's README or routing brief, the locks and the user's request.
- **Identify differential pairs first**: name convention (`*_m`/`*_p`, `*_n`/`*_p`, `*+`/`*-`), a
  declared `special_routing_profile`, a `.kicad_dru` rule, or shared netclass pair geometry.
- **Classify nets** with `classify_pcb_nets`. `plane_connected` rails reach their pads through a
  zone and short stubs; `power_track` rails are drawn; the rest are signals. `fanout_layers` names
  the pours a plane-class net can drop into, also on stacks whose inner layers are typed `signal`.
- **Size the power rails.** Track on a non-ground rail that has no netclass of its own is refused
  (`needs_power_budget`). Run `plan_pcb_power_distribution` after the plane zones exist and apply it
  with `apply_pcb_power_distribution_rules`; with no complete budget, give the rail a netclass with
  `set_netclass_fields` from the project's stated width, record the source, and carry the
  outstanding current check into the handoff. Budget inputs and margin: `tool-semantics.md`
  "Power distribution". On a `mixed` or `plane` rail the plane layer's number is the pour's minimum
  neck (`per_layer[...].minimum_zone_neck_mm`), not a track width. Respect every `forbidden_bridges`
  entry of the power tree; rails of the same voltage stay separate.
- **Settle fine vias.** A patch with vias is refused while the fine-via assignment is open
  (`fine_via_assignment_pending` / `_unverified`): apply the `recovery_action` without asking.
- **Check Board Setup against the parts.** A netclass clearance above a footprint's own pad gap
  produces DRC errors no path can clear (`footprint_intrinsic_pad_gaps`). Resolve it with a
  confirmed `add_local_clearance_rule` scoped to those nets. A netclass below the board floors is
  corrected with `set_netclass_fields` after confirmation, never by editing `.kicad_pro`.

## Copper order

1. **Plane zones** on the plane-role inner layers, right after placement. A single GND pour uses
   `create_pcb_workspace_gnd_zone`; more than one zone is one `create_pcb_workspace_zones` call. A
   rail's source pad that reaches its plane only through thermal spokes carries a fraction of the
   rail: set it `solid` with `set_pad_zone_connection`, then `fill_zones` (pcb-review
   `pcb.power.entry_current`).
2. **Differential pairs and other constrained nets**, while the space is empty.
3. **Plane drops**: for each plane-carried pad, a via beside the pad and a short stub at the rail's
   width, one patch for many pads, closed with `fill_zones`. Leave the escape of neighbouring signal
   pins open; a fence of GND vias in front of a connector is the usual way to seal it.
4. **Track-carried power** at the widths chosen above. Grow the trunk from the source pin and branch
   to the loads; do not chain a high-current path through a small load's pad.
5. **Ordinary signals.** Start with the connections that have the fewest ways through: fine-pitch
   escapes, the densest channel, and buses that must stay together. Short local nets (oscillator,
   regulator feedback, level shifter) go in early because they have only one sensible path.
6. **Outer GND pours**, `plan_pcb_stitching_vias` → `stitch_pcb_workspace_vias`, one refill, final
   DRC. The stitching layer-change pass serves the L1 reference-plane transition targets; draw a
   return via by hand for a target the plan leaves unserved.

## Workflow

### 1. See the whole board

- Render the board once at low resolution (`render_pcb_region`) and list what is open with
  `report_pcb_open_connections`. `report_pcb_pad_connection_distances` gives the straight-line list.
- Sketch the channel plan before any coordinate: which direction each layer mostly runs, which bus
  uses which gap, where layer changes sit. Lanes between two parts keep the order of their pads;
  every inversion costs a crossing on another layer. `lane_order_crossing` from the placement gate
  already lists them.

### 2. Take one region

- Render `region_mm` with the relevant copper layers, then `read_pcb_region_slice` on the same
  rectangle with the same layer names, using `nets` to narrow it. Slice continuations are next-hop
  evidence; read a whole net or the full graph only when the decision depends on it.
- The numbers that decide a channel: track width `w`, clearance `c`, gap `g` between two pieces of
  foreign copper. One track fits when `g ≥ w + 2c`; `n` tracks fit when `g ≥ n·w + (n+1)·c`. A via of
  diameter `d` needs `d + 2c` in every direction on **every** layer it spans, and hole spacing on top.
- For a doubtful straight run, `explain_pcb_connection_spatial_context` gives the free window and
  what closes it; `explain_pcb_obstacle` gives the exact region a track centre may not enter.

### 3. Decide the paths

- **Escape first, then travel.** Leave a pad along its long axis. Between two same-pitch pads the
  window is width-bound on that layer; outward it usually is not. A pin whose outward side is
  blocked changes layer through a via just beyond the row.
- **Fine pitch.** When the rail or signal width does not fit the pin field, in this order: exit
  outward at full width, change layer, use a short neck, or a confirmed `add_local_clearance_rule`
  scoped to that net. Plan neighbouring pins together so they share the field.
- **Layer changes.** Use `through` vias unless the fabrication profile allows HDI. Two vias on a
  signal are normal; a detour around half the board to avoid them is not. Change the reference plane
  only near a ground via or decoupling capacitor.
- **Plane layers carry planes.** Do not run ordinary signals on a plane-role layer; a track there
  splits the return path of everything above it. A two-layer board becomes four-layer only through
  `migrate_pcb_to_default_four_layer` (SKILL operating rule 1).
- **Branches.** On a declared signal path, draw the trunk from driver to receiver first and tee
  pull-ups and test points onto it with short stubs.
- **Leave room for others.** Before closing a gap, look at the unconnected pads around it.
  `detail.copper.sealed_pads` names pads of other nets that your copper leaves without a way out. It
  does not block the commit, because you may be about to route that pad another way; it is a defect
  if you are not.
- **Arcs** (`add_arc_track`) are accepted, but straight 45-degree copper is measured more completely
  by the evaluators.

### 4. Preview, correct, commit

```json
{"workspace_path": "...", "dry_run": true,
 "must_join": [["U1.3", "R4.1"], ["U1.4", "R5.1"]],
 "operations": [
   {"op": "add_track", "arguments": {"net_name": "/SDA", "layer": "F.Cu", "width_mm": 0.2,
     "start": [101.2, 54.0], "end": [103.0, 54.0]}},
   {"op": "add_via", "arguments": {"net_name": "/SDA", "at": [103.0, 54.0],
     "size_mm": 0.6, "drill_mm": 0.3}}]}
```

Read `detail.copper`:

| Field | Meaning | What to do |
|---|---|---|
| `clear` | no finding, nothing opened, every `must_join` pair joined | commit the same operations with `dry_run=false` |
| `findings[]` | an added item breaks a clearance, hole, edge or keepout rule; `operation_index` names it | move that item by the shortfall it reports |
| `not_joined[]` | a `must_join` pair is still open | an endpoint misses its pad, a layer change has no via, or a plane connection has no `fill_zones` |
| `opened[]` | a pair that was joined came apart | the patch removed copper it did not replace |
| `sealed_pads[]` | another net's pad has no way out any more (advisory) | shift the copper, or route that pad in the same batch |

A commit is refused on the first three, or on a new KiCad DRC error, and then writes nothing: fix the
operations and send the whole batch again. After a commit, check `applied: true` as SKILL rule 5
says, render the region again and compare it with what you intended.

### 5. When a connection does not fit

Take the cheapest remedy that addresses what is actually in the way:

1. **Another path**: the other side of the obstacle, another layer, an earlier layer change.
2. **Re-route your own copper.** Look at what holds the channel (`report_pcb_congestion_region`,
   `primary_blockers`). If that net has another way, remove its segments and draw both nets in one
   patch. Prefer moving the net with the shorter detour; expect the loss to move rather than vanish
   and say so when it does.
3. **Re-order the channel**: when several nets compete for one gap, redraw the group with the lanes
   in pad order instead of patching the last one.
4. **Move a part** (below).
5. **Ask**: a layer, a rule, a part or an outline change is the user's decision (`needs_user`).

If the same connection fails twice for the same reason, stop adjusting coordinates and look again:
render the region, check the obstacle's true shape with `explain_pcb_obstacle`, and confirm the
width and clearance you assumed.

**Moving a part.** Only when the ladder above is exhausted for a named blocker that belongs to a
movable footprint, and placement is not fixed by a lock, an anchor or the user. Prefer the part with
the fewest attached tracks. One patch removes the copper attached to its pads, moves it
(`place_footprint`), and draws the new copper, with `must_join` listing every pair that was
connected. Pass the pose through `preview_pcb_placement` first and re-run `validate_pcb_placement`
after. A larger rearrangement is a new placement round (`placement.md`), on a board whose copper in
that area has been removed.

**Before reporting `blocked`**, name the connection, the objects that close it on each usable layer,
the paths tried, and the constraint that forbids the remaining remedy.

### 6. Pairs, buses and matched lengths

- **Draw both lanes of a pair in one patch**, at the width and gap of its netclass, `.kicad_dru` rule
  or profile. `target_spacing_mm` in a profile is centre to centre (width + gap). Keep the lanes
  parallel along the trunk, split only at the pads, and give both the same number of vias, placed
  side by side. No foreign copper between the lanes.
- The width and gap of an impedance target come from the fabricator's calculator
  (`routing-tool-semantics.md` "Impedance geometry comes from the fabricator"). When the project
  gives neither, report which dimension needs a source.
- If the P/N order is inverted between the ends, cross once: one lane stays on its layer without a
  via, the other hops over it with two. Check first whether turning a part removes the inversion.
- **Skew**: measure with `evaluate_pcb_differential_pairs` and compare with the pair's timing budget
  (`skew.timing`). Only when it is over, lengthen the shorter lane near the end that caused the
  mismatch with 45-degree bumps, each bump and gap at least three track widths long. Do not tune a
  pair that is inside its budget.
- **Match groups**: `check_pcb_workspace` judges each declared group in time
  (`pcb.signal_path.match_group`). Bring only the paths it names within the budget. Meanders of a
  pair are coupled bumps on both lanes; bumps on one lane break the coupling.
- A pair without a timing budget is still routed as a pair; record the missing budget for signoff.
- Keep vias of other nets away from high-speed copper (three track widths is a sound default), GND
  return vias excepted.

### 7. Zones and fill

- GND zones use the same `pad_connection` on every layer, and prefer `thermal`. A `starved_thermal`
  pad has no room for its spokes: set that pad `solid` with `set_pad_zone_connection`, then
  `fill_zones`. A pin the pour cannot reach needs `add_local_clearance_rule` with
  `scope: {net: <zone net>, items: zone}`.
- A per-region solid/thermal split is several non-overlapping zones on one layer. Zone outlines are
  caller-supplied until `Edge.Cuts` exists.
- **A fill is a snapshot.** Copper added afterwards leaves it stale and the DRC of that commit is
  `intermediate`: only zone-citing findings are deferred. Refill once per batch of work, not once
  per layer. To judge a stale board without changing it, use `read_pcb_drc_report(refill_zones=true)`.
- A pour split into islands is a real open (`zone_fragment`): join the fragment with a via or a
  track; a refill never joins it. New tracks can split an existing pour, so check opens on the whole
  board after the refill.
- After fill, `analyze_pcb_postfill` reports islands, necks and sampled return paths. Its
  `served_pad_count` is not a connectivity ratio; connectivity comes from DRC `unconnected_items`.
- The final refill DRC (`drc_phase="final"`) must have no deferred findings (`tool-semantics.md`
  "DRC schedule").

### 8. Evaluate what was routed

Run these on the settled board, connections first and refinement second:

- `check_pcb_workspace`: the L1 checks pcb-review repeats (DRC, connectivity, parity, style gate,
  signal paths, reference planes, power entry, assembly spacing). Resolve every blocker.
- `report_pcb_open_connections`: read `drc_cross_check`; when it disagrees with DRC, DRC is right.
- `evaluate_pcb_route_quality`: length, vias, bends, parallel runs, `footprint_wraps` and copper
  under connectors, with the nets worth a second look. The score ranks candidates and never gates.
  Decide every footprint wrap and `connector_underbody` finding: repair it or accept it with a
  reason. Redraw a net marked `route_too_long` when a shorter legal path exists.
- `evaluate_pcb_differential_pairs` whenever a selected net looks like a pair, however it was drawn.
  KiCad's suffix rule matches only `+`/`-` and `P`/`N`; pass `*_m`/`*_p` pairs in `declared_pairs`
  (`identification.near_miss_suffix_pairs`).
- `evaluate_pcb_acid_angles` after the opens are closed; decide every violation.
- `evaluate_pcb_track_overlaps` for copper that entered the board another way; collapse it with
  `cleanup_pcb_workspace_track_overlaps`. Clear leftover stubs with
  `remove_net_copper {dangling_only: true}`.
- To state a style preference (via budget, layer direction, what a candidate is ranked by), validate a
  `style_profile.v1` with `compile_pcb_style_profile` and pass it to the evaluator. It changes how
  copper is judged, not how it is drawn.

### 9. Stage result

Carry into SKILL step 6: the candidate path and hash; the patch receipts; the connectivity evidence
for every selected net; the route-quality and pair-quality summaries; necks, local clearance rules
and accepted findings with their reasons; and, when anything is still open, each connection with the
objects that close it and the remedy that remains.

Keep a run record as you go: one line per batch with what it connected, and one per failed attempt
with the connection and the blocker. It is what stops a later session from repeating a dead end.

Do not report a routed candidate as verified: SKILL step 6 closes the mutation.

## Status semantics

- `routed`: every selected connection has copper and connectivity evidence at the final candidate
  hash. Not a release grant and not a DRC verdict.
- `partially_routed`: connections are open and a remedy of step 5 is still untried.
- `capacity_limited`: connections are open because the channel is measurably full (gap, width and
  clearance stated) on every usable layer. Report which remedy would raise the capacity.
- `blocked`: a connection is closed and the remaining remedy is forbidden or needs confirmation.
- `stale`: the candidate hash changed; read the region again.
- `unsupported`: a required via, zone or special-net capability is absent, or a tool defect blocks a
  legal step (rule 9).
- `needs_user`: relaxing a hard constraint, a high-risk netclass change, or a waiver is required.

Never report `routed` as `release_ready`. Release is decided only by a published `pcb_review.v1`
whose `gate_result.release_allowed` is true and whose `gate_result.input_hashes.board` equals the
candidate hash.
