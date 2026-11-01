# PCB Displacement Tool Semantics

Every tool here is read-only except `refine_pcb_workspace_pad_distance`. Placement moves that the
agent decides go through the `pcb-generation` workspace mutation tools; this skill adds the
measurement and the final deterministic shortening pass.

This document does not list the available tools or restate their input parameters — the MCP server
publishes each tool's name, description and complete input schema (a loaded tool definition is the
full schema; do not re-fetch it) and gates visibility by skill profile; `get_tool_input_schema` is
only for a tool the profile or workflow phase hides. Do not add a
`| Tool | Use |` table here; it would be a second copy of a description that can go stale.

The `| Field | Meaning |` tables below are a different matter and are load-bearing. The server's
published `outputSchema` for these tools is an open `{"type": "object"}` with no field names and no
descriptions, so a response field's meaning exists nowhere else. The same is true of the call-order
and ownership tables: sequence and boundaries are not properties of any single tool.

## The tools a placement round actually calls

Two of these are owned by `pcb-generation` but are on this skill's normal path. Do not go read that
skill to find them.

| Step | Tool | Call it as |
|---|---|---|
| Bind | `pcb_generation_capabilities` | `response_profile="compact"`; read `pad_distance_displacement` |
| Measure | `report_pcb_pad_connection_distances` | Bounded `max_connections`; `response_profile="compact"` is one line per connection |
| Envelope | `read_pcb_generation_graph_slice` | `projection="placement_envelope_compact"` for the footprints in scope; `projection="footprint_pose_compact"` when only the pose is needed |
| Decide | `preview_pcb_placement` | Projects the operations and returns the gate, the distances and the resulting pads. Never mutates, needs no workspace. Call it before every move batch |
| Move | `apply_pcb_placement_patch` | `place_footprint` / `move_footprint` / `rotate_footprint` / `set_footprint_locked`, each bound to an exact `kicad_uuid` (the lock op takes `target:{reference}`). Pass `validate_placement_clearance_mm` to gate in the same round trip; under `dry_run` the gate is evaluated on the projected post-patch board |
| **Gate** | `validate_pcb_placement` | The placement gate, standalone. Run it after every applied move batch — KiCad's courtyard DRC trusts library courtyards that may exclude pads or body |
| Shorten | `plan_pcb_pad_distance_refinement` | Never mutates; inspect the plan before applying |
| Apply | `refine_pcb_workspace_pad_distance` | Consumes that exact plan, atomically, inside the candidate |

`report_pcb_pad_bridge_groups` is **not** on the per-round path: the distance report already carries
the merge. There are exactly two calls it is right for, both at most once per placement session —
auditing `max_intra_footprint_span_mm` when an owed bridge is long enough to be a routing cost, and
obtaining `owed_bridge_connections` for the handoff when every distance report was read under the
compact profile. Reading the distance report once with `response_profile="full"` covers the second
case instead; pick one, not both.

## Move

Use `apply_pcb_placement_patch`, **not** `apply_pcb_workspace_patch`. Same workspace freshness
checks, same receipts, same atomicity — restricted to `move_footprint`, `rotate_footprint` and
`set_footprint_locked {target:{reference}, locked}`, both in the schema and as a server-side check.
Placement refinement freezes locked footprints, so lock mating connectors once their pose is final. The full patch tool publishes the argument models for
tracks, vias, zones and outlines too, which is roughly five times the input schema for operations a
placement round can never legally use, and that schema is re-sent on every MCP reconnect. Reach for
the full tool only when the same transaction genuinely has to carry copper.

Set `validate_placement_clearance_mm` to run the gate on the result inside the same call; the
verdict and any offending pairs come back under `placement_validation`. A non-dry run that leaves
the gate failing is reported, not rolled back — plan to fix forward.

### What a dry run buys

`dry_run=true` validates the **patch**: that each operation parses, that every `kicad_uuid` binds to
a real object, that no target is locked or ambiguous. It also evaluates the *result*: the operations
are projected onto an in-memory board, and both `checks.counts` and any `placement_validation`
describe that projection, labelled `evaluated_on: "projected_post_patch"`. `placement_validation.
board_hash` is the projection's hash, not the candidate's.

Two labels are load-bearing. `evaluated_on` says which board a verdict is about — `candidate_board`
on a real apply, `projected_post_patch` on a dry run. And a `placement_validation` of
`{"status": "not_requested", "reason": "validate_placement_clearance_mm_not_supplied"}` means no
gate ran; it is never a pass. Nothing returns `gate.passed` for a board it did not evaluate.

To measure a pose you have not committed to a workspace at all, use `preview_pcb_placement` below —
it needs no workspace and consumes no freshness.

### Deciding before committing

`preview_pcb_placement(board_path, operations, clearance_mm, response_profile="compact")` returns
`pcb_placement_preview.v1` and mutates nothing; `response_profile="full"` returns the unabridged
blocks. It projects `place_footprint` / `move_footprint` / `rotate_footprint` onto an
in-memory board and measures that projection with the same gate and the same ranked distance report
you would run afterwards.

| Field | Meaning |
|---|---|
| `verdict.placement_gate_passed` | The gate on the projected poses |
| `verdict.signal_distance_before_mm` / `_after_mm` / `_delta_mm` | What the move buys; negative delta is shorter |
| `placement_validation` | The full `pcb_placement_validation.v1` block for the projection |
| `distance_summary` | `summary`, `by_net` and the ranked `connections` for the projection |
| `moved_footprints[].before` / `.after` | Origin and rotation, before and after |
| `moved_footprints[].pads_before` / `.pads_after` | Board and footprint-local pad coordinates |

`pads_before` / `pads_after` are the rotation self-check. `rotation_deg` is counter-clockwise with y
pointing **down**, and a sign error produces a pose that reads entirely plausible in degrees while
putting every pad on the wrong side. Comparing the two pad lists is the cheap way to see it before
it reaches the board.

This replaces the apply-measure-repair loop: decide with `preview_pcb_placement`, commit with
`apply_pcb_placement_patch`.

## The placement gate

`validate_pcb_placement(board_path, clearance_mm, scope=...)` returns `pcb_placement_validation.v1`
and is the **only** tool that evaluates this skill's gate. It never mutates and never proposes a
pose.

A clean DRC is not evidence of a legal placement: KiCad does not run courtyard-overlap checks by
default, so a board with two parts stacked on each other reports zero DRC violations. Likewise
`apply_pcb_workspace_patch(dry_run=true)` reports only whether the *edit* is well formed.

| Field | Meaning |
|---|---|
| `gate.passed` | The whole verdict. False when any blocking count is non-zero |
| `gate.*_count` | Blocking findings split by envelope collision, keepout, containment, hard constraint |
| `gate.envelope_collision_basis_counts` | Envelope collisions split by `envelope_basis` (below) |
| `gate.kicad_courtyard_overlap_count` | Envelope collisions whose bare courtyards overlap — the subset KiCad's own check would report |
| `gate.soft_constraint_error_sum` | Soft error total. Never blocking; use it to compare two legal placements |
| `envelope_collisions[]` | The offending **pairs**, with `kind` = `envelope_overlap` (already interpenetrating) or `envelope_clearance` (gap under `2 * clearance_mm`) |
| `envelope_diagnostics[]` | One row per library footprint whose courtyard does not cover its own pads, fab body or silk, or hugs its pads: `library_id`, `references`, `envelope_source`, and `diagnostics[]` with `code`, `max_protrusion_mm` (`max_margin_mm` for `courtyard_hugs_pads`), `pad_numbers`, `enforced`. `gate.envelope_diagnostic_counts` counts references per code |
| `silk_clearance_findings[]` | Only with `include_silk_extent=false`: pairs the silk outlines alone would collide, `blocking: false` |
| `keepout_collisions[]` | Board keepouts and footprint-embedded keepouts, with owner and intruder |
| `containment_failures[]` | Footprints outside the Edge.Cuts outline |
| `hard_constraint_violations[]` | Per-constraint `constraint_id` and `error` |
| `scope.include_silk_extent` | Whether silk extensions were enforced |
| `not_checked` | Copper clearance, drill, silkscreen text (all silkscreen when `include_silk_extent=false`), thermal, manufacturing. Those remain DRC's job |

### What the envelope is

The envelope is **not** the courtyard. It is the library's base outline — `F.CrtYd`/`B.CrtYd`, else
the fab body, else the land pattern — **plus every pad, the `F.Fab`/`B.Fab` body and every
footprint silk graphic that protrudes from it**. Imported libraries routinely draw a courtyard
smaller than their own copper or body: an FFC whose courtyard stops 2.8 mm short of its mounting
pads, 0402s whose silk sits 0.2 mm outside a courtyard drawn on the pad edges, a SOT-23-5 whose
pad-box courtyard leaves 0.25 mm of body out at each end. Checking the courtyard alone let a
neighbour sit 0.01 mm from a mounting pad and pass, let two SOT-23-5 bodies touch (JLCPCB
rejected that PCBA order), and left dozens of `silk_overlap` / `silk_over_copper` DRC warnings
behind a gate-legal placement.

| Field (`placement_envelope`) | Meaning |
|---|---|
| `source` | The base outline: `courtyard`, `fab` or `pad_envelope`. Unchanged meaning |
| `envelope_source` | What is enforced: `source` plus `+pads`, `+fab` and/or `+silk` when they protrude. Equal to `source` for a well-formed footprint |
| `polygon_roles` | One role per polygon: the base `source`, `pad:<number>`, `fab_body`, or `silk`. The bare courtyard is the `courtyard` members alone |
| `diagnostics[]` | `courtyard_smaller_than_pads` / `_fab` / `_silk` with `max_protrusion_mm` (and `pad_numbers`), and the advisory `courtyard_hugs_pads` with `max_margin_mm`: the courtyard is within 0.05 mm of the pad box on every side, so it almost certainly excludes the body. All are library defects; report them |

Members inside the base add nothing and are not stored, so a footprint whose courtyard covers its
pads, body and silk has exactly its courtyard as envelope. Footprint text (reference and value
fields) is never part of it. The same envelope drives the gate, `preview_pcb_placement`, the
shortening pass and the global layout and repair planners; the fan-out check ignores the fab-body
and silk members, because a track escapes under a body and under silk.

Every envelope finding says which layer of that union it needs:

| Field | Meaning |
|---|---|
| `envelope_basis` | `base_envelope`: the base outlines alone already fail. `pad_extension`: only once protruding pads join. `fab_extension`: only once the protruding fab body joins. `silk_extension`: only once protruding silk joins |
| `kicad_courtyard_overlap` | Whether the bare `F.CrtYd` outlines overlap at zero clearance — KiCad's own `courtyards_overlap` semantics. `null` when either footprint has no readable courtyard |
| `witness.first_polygon_role` / `second_polygon_role` | The member that realises the gap, e.g. `pad:25` against `courtyard` |

A `pad_extension`, `fab_extension` or `silk_extension` finding blocks exactly like a courtyard
overlap. It is what KiCad's courtyard check cannot see, not a weaker grade of violation.

`include_silk_extent` (default `true`) decides whether silk blocks. Set it to `false` only when the
user accepts silk-overlap DRC warnings; the gate then reports the pairs only silk would have caught
as `silk_clearance_findings`, informative. Pads and the fab body are never optional. A footprint
with neither fab body nor silk and a `courtyard_hugs_pads` courtyard is then checked by its pads
alone. Pass the same value to
`validate_pcb_placement`, `preview_pcb_placement` and both shortening-pass tools, or the pass can
propose a pose the gate rejects. `apply_pcb_placement_patch`'s inline gate and the global layout and
repair planners always include silk.

Every envelope and keepout finding carries the geometry needed to fix it in one move rather than
guessing and retrying:

| Field | Meaning |
|---|---|
| `exact_separation_mm` | Signed polygon-to-polygon separation. Positive is a real gap; negative means the outlines already interpenetrate |
| `shortfall_mm` | How much of `required_gap_mm` is still owed. **This is the distance to move**, not `bbox_separation_mm` |
| `witness.first_point_mm` / `second_point_mm` | The closest point pair — the exact place the two envelopes are too near |
| `witness.first_polygon_index` / `second_polygon_index` | Which member polygon is responsible, out of `*_polygon_count`; `*_polygon_role` names it |
| `bbox_separation_mm` | Broad-phase only. Retained for continuity; **do not size a move from it** |

The last row matters for non-convex envelopes. A module whose courtyard is a body plus a separate
antenna bar is not its bounding box: a part sitting in the notch beside the bar can be a comfortable
fraction of a millimetre away while `bbox_separation_mm` reads like thirteen millimetres of
interpenetration. Use `shortfall_mm` to size the move and `witness` to know which way and against
which part of the envelope — for a T-shaped courtyard, "which polygon" is the only part of the
answer that says whether the offender is against the body or against the antenna.

Each footprint owns half the gap, so a pair must be `2 * clearance_mm` apart — that doubled value is
echoed as `scope.pair_clearance_mm`.

`scope` selects containment handling: `preboard` never checks it (a pre-board workspace legitimately
has no Edge.Cuts), `board` requires an outline and errors without one, `auto` (default) checks it
when the board has one and reports `scope.containment_skip_reason` when it does not. Pass
`footprint_ids` to restrict the report to pairs touching an explicit set; pass the same
`placement_constraints` the workspace is bound to, or hard constraints will not be evaluated.

## Measure

`report_pcb_pad_connection_distances` returns `pcb_pad_distance_report.v1`:

- `connections[]` — sorted signal-first by descending distance. Under the default
  `response_profile="compact"` each row is `{rank, net, from: "U2.5", to: "U1.2", mm, role, long}`.
  `full` adds `manhattan_mm`, `connection_id`, and `from`/`to` terminals carrying `group_id`,
  `pad_id`, `bridged_pads`, `position_mm` and `locked`.
- `summary` — `connection_count`, `signal_connection_count`, `total_signal_distance_mm`,
  `max_signal_distance_mm`, `long_connection_count`, the threshold used, and `include_plane_nets`.
- `by_net[]` — one row per net: `{net, net_name, role, edge_count, total_mm, max_mm,
  longest_connection_rank}`, ordered signal-first by descending `total_mm`. This is the "which net
  is worst overall" question, which a ranked edge list cannot answer without summing it by hand.
  Rolled up over **every** connection, so the totals stay honest when `connections[]` is truncated.
- `pad_bridging` — merge counts. The compact profile omits `owed_bridge_connections`; the full
  profile inlines it, and `report_pcb_pad_bridge_groups` is the other way to get it. The handoff
  requires the list itself, not the count, so plan one full read or one bridge call.
- `topology` — per-net Euclidean minimum spanning tree over merged terminals. Distance is measured
  between the nearest members of the two terminals.

`rank` identifies a row **within one `board_hash`**. It is not stable across a move: re-read the
report after applying a patch rather than carrying ranks over.

Bounded by default via `max_connections`; `truncated` says whether the tail was cut. Raise
`long_connection_threshold_mm` for a physically large board, lower it for a dense module.

Set `include_plane_nets=false` to drop `GND`/rail connections entirely when the board will close
them with a zone.

The default differs between the two tools on purpose, and each response says which it used. The
report defaults to `true`, because a picture of the board that hides its rails is not a picture of
the board; it echoes the choice in `summary.include_plane_nets`. The shortening pass defaults to
`false`, because a plane is closed by a zone and letting it into the objective drags placement
toward nets nobody is going to route point-to-point; it echoes the choice in
`objective.include_plane_nets`. Read the echo instead of assuming either default.

`report_pcb_pad_bridge_groups` defaults to `bridged_only=true`: a single-member group is a pad that
is only itself, neither a merge nor an owed bridge, and on a real board those are the large majority.
`omitted_unbridged_group_count` and the unchanged `group_count` prove nothing was hidden silently.
Set `bridged_only=false` for the full partition, `response_profile="full"` for pad UUIDs.

## Shorten

`plan_pcb_pad_distance_refinement` plans (on a workspace candidate, under the workspace's bound
placement constraints), `refine_pcb_workspace_pad_distance(plan_id)` replays that exact plan
atomically inside the candidate; it takes no planning argument and refuses a plan once the
candidate or its placement constraints changed. Both return / embed `pcb_pad_distance_refinement.v1`:

| Field | Meaning |
|---|---|
| `status` | `planned` when at least one legal improving move exists; `no_change` when the input placement stands |
| `objective` | `baseline_total_mm`, `final_total_mm`, `improvement_mm`, `improvement_ratio`, and whether plane nets were counted |
| `operations` | `move_footprint` / `rotate_footprint` only, each bound to an exact `kicad_uuid` |
| `moved_footprints` | Per-footprint `from`/`to` pose and `displacement_mm` |
| `preserved_footprint_ids` | Footprints that kept the agent's pose. A long list is a good outcome |
| `frozen_footprints` | Footprints excluded, with `reason`: `locked`, `layout_anchor`, `missing_exact_uuid`, `incident_copper_present`, or `pad_escape_regression` (kept at the agent's pose because the planned poses left a pad's escape worse than the agent's placement; `regressions` lists each `pad`, the `evaluator` — `fanout_feasibility`, the gate's fan-out check, 0 none / 1 informative / 2 blocking, or `coarse_pad_escape`, the coarse planner's pad escape deficit — and `before`/`after`) |
| `attempts` | Per-round accepted moves with incident-net length before/after |
| `stop_reason` | `no_improving_legal_move`, `round_budget_exhausted`, or `no_movable_footprint` |
| `constraints.envelope` / `constraints.include_silk_extent` | Which envelope every candidate was checked against — the gate's, under the same silk policy |

Parameters worth setting deliberately:

- `clearance_mm` — required; take it from the project netclass, never invent it.
- `search` — the candidate search, all optional: `trust_region_mm` (how far a footprint may drift
  from the agent's decision; small preserves intent, large finds more improvement), `grid_mm`
  (candidate spacing inside the trust region), `max_candidates_per_footprint` and `max_rounds`
  (budget), `min_improvement_mm` (the improvement a move must deliver to be worth taking), and the
  tie-break `congestion_grid_mm` / `congestion_radius_mm`.
- `allow_rotation` — default `false`. Rotation is normally an intent decision, not a distance one.
- `include_plane_nets` — default `false`. A `GND` pad is far from another `GND` pad on every board.
- `footprint_ids` — restrict the pass to an explicit set.
- `include_silk_extent` — default `true`; must match what the gate will be run with.

The plan never moves a footprint with incident copper: run it before routing.
`refine_pcb_workspace_pad_distance` writes `pad-distance-report.json` on a real apply.

`distance_report_before` / `distance_report_after` are returned **under `response_profile="full"`
only**. The compact response omits both, and there is nothing else in it that shows the pass's
effect on ranked distance — so under compact, confirming the improvement costs a separate
`report_pcb_pad_connection_distances` call. That extra call is necessary, not redundant. Ask for
`full` on this one call when you want the before/after in the same round trip.

`objective.improvement_mm`, where present, is the optimizer's own objective and not the report
totals you compare across rounds; it is not a substitute for the before/after pair.

## Pose semantics

These are contract, not implementation detail. Guessing either one wrong corrupts every pose in a
batch, and the corruption is not visible in a DRC result.

**`rotate_footprint.rotation_deg` is absolute, not a delta.** `{"rotation_deg": 90}` leaves the
footprint at 90 degrees no matter what it was before; it does not add 90. The same holds for
`move_footprint.position`, which is an absolute board coordinate. Neither operation is idempotent
in the "apply twice for double the effect" sense — applying either twice is a no-op.

**A KiCad angle is counter-clockwise as drawn, and board files store y downwards.** Rotating local
footprint geometry to board coordinates is therefore:

```
x_board = x_origin + x·cos(θ) + y·sin(θ)
y_board = y_origin − x·sin(θ) + y·cos(θ)
```

Note the signs: this is a rotation by `−θ` in the raw matrix sense. Using `+θ` produces the mirror
image of every rotated footprint, which reads as plausible and is wrong.

**A footprint origin is not its envelope centre.** The origin is wherever the library author put it,
which for a two-terminal switch is routinely pad 1 and for a right-angle receptacle is often off the
body entirely. `position` moves the *origin*; `bbox` describes the *envelope*. The vector between
them is `envelope_offset_mm` on both `footprint_pose_compact` and `placement_envelope_compact`, in
the footprint-local frame and therefore independent of the current rotation. Place by

```
origin = desired_envelope_centre − rotate(envelope_offset_mm, θ)
```

rather than assuming they coincide, or a part will sit visibly off its intended spot by a
part-specific amount.

## Symmetric pairs

A `mirror_pair` placement constraint states that two footprints sit symmetrically about a board
axis. Pass it in `placement_constraints` to `validate_pcb_placement`, the refinement planner, or
`plan_pcb_initial_layout`.

| Field | Meaning |
|---|---|
| `source_object_id` / `target_object_id` | The pair. UUID-backed |
| `axis` | `vertical` (mirrored left–right) or `horizontal` (mirrored top–bottom) |
| `axis_position_mm` | The mirror line. Omit for a **free axis**: the pair may sit anywhere together, and only the coordinate that must be equal across the mirror is constrained |
| `rotation_rule` | `mirror` (default, θ → −θ), `opposed` (θ → θ+180), `same` (θ → θ), `free` |
| `tolerance_mm` / `rotation_tolerance_deg` | Slack before any error is reported |
| `strength` | `hard` blocks the gate; `soft` (default) contributes to the score |

It constrains **poses, not land patterns.** A reflection is not a rotation, so for a footprint that
is not itself symmetric about the mirror axis no rotation reproduces a mirrored land pattern — that
needs a side flip, which this milestone does not implement. In practice:

- Two identical connectors on facing edges → `rotation_rule="opposed"`.
- A differential pair or a matched RC pair side by side → `rotation_rule="same"`.
- `mirror` is exact only when the land pattern is itself symmetric about the axis, or when the two
  parts are already on opposite board sides.

## Placement packet fields

`pcb_generation_input.v1` (workspace `generation_input`) carries the merged view directly:

| Field | Meaning |
|---|---|
| `pad_bridging` | Merge policy, counts, and `owed_bridge_connections` |
| `pad_distance_priority` | The top ranked connections, same ordering as the full report |
| `netlist[].nodes` | One node per merged terminal, each with `bridge_group_id` and `bridged_with` |
| `netlist[].bridged_nodes` | The collapsed same-footprint duplicates and the pad representing them |
| `component_blocks[].pads[].bridge_role` | `representative` or `bridged_duplicate` |
| `component_blocks[].allowed_rotation_codes` | The rotations a pose decision may use |

Read the packet through the workspace artifact tools with an explicit non-root JSON Pointer; do not
inline it.

`component_blocks[].dimensions` is a **bounding box**, not an occupancy envelope, and it says so:

| Field | Meaning |
|---|---|
| `measure` | Always `axis_aligned_bounding_box` |
| `bbox_status` | Envelope quality (`exact` / `degraded`). Also present under the older key `status` |
| `envelope_shape` | `rectangle`, `convex_polygon`, `non_convex_polygon`, `multipolygon`, `bbox_only` |
| `bbox_fill_ratio` | Envelope area over bbox area. **The one number to check.** Well under 1.0 means the box claims area the part does not occupy |
| `envelope_area_mm2` | The actual polygon area |
| `geometry_available_via` | Where to get the exact polygons |

For a non-convex courtyard — a radio module whose antenna keepout cuts notches out of the body
outline — the bbox overstates occupied area badly, and a layout planned against it will be wrong in
a way that is expensive to undo. Anything below about 0.9 is a stop-and-read-the-polygons signal.

Get those polygons from
`read_pcb_generation_graph_slice(projection="placement_envelope_compact")`: it returns
`placement_envelope.placed_geometry.polygons` in board coordinates — the enforced envelope, with
`envelope_source`, `polygon_roles` and `diagnostics` — plus each
`footprint_keepouts[].placed_outline`, without the land pattern's per-pad polygons that
`projection="full", include_geometry=true` emits twice over. Take local pad geometry and
`allowed_rotation_codes` from the packet; take the envelope from the slice.
`footprint_pose_compact` adds `envelope_source` only for a footprint whose courtyard does not cover
its own pads or silk — a cheap flag that the bbox there is wider than the courtyard.

`dimensions` and `envelope_area_mm2` describe that same enforced envelope; the area counts a pad
that overlaps the courtyard once.

## What belongs to another skill instead

| Need | Tool | Owner, and why not here |
|---|---|---|
| Create/resume/checkpoint/publish a workspace | `create_pcb_generation_workspace*`, `resume_*`, `publish_*` | `$pcb-generation` — this skill never owns workspace identity |
| Deterministic global placement from scratch | `plan_pcb_initial_layout`, `layout_pcb_workspace` | `$pcb-generation` — solver-first placement is the approach this stage replaces; use it only for a bulk starting arrangement |
| DRC, connectivity, round-trip, release | the verification and publish tools | `$pcb-generation` — placement quality is never a release grant |
| Repair a routing failure that already has copper | `plan_pcb_local_displacement`, `plan_pcb_joint_displacement`, `plan_pcb_placement_repair_loop` | `$pcb-routing` — those consume `pcb_layout_feedback.v1` and rebuild the incident-net closure in the same transaction as the move |
| Route, rip up, fill copper | the routing and zone tools | `$pcb-routing` — every track, via and zone belongs to the copper stage |
