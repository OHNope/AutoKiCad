# PCB Displacement Tool Semantics

Response field meanings for this skill's tools. The tools publish open output schemas, so these
tables are the only place the fields are described; tool names, parameters and defaults are in the
live tool descriptions and input schemas.

## Move

### What a dry run buys

`apply_pcb_placement_patch(dry_run=true)` validates the **patch**: that each operation parses, that
every target binds to a real object, that no target is locked or ambiguous. It also evaluates the
*result*: the operations run on a staged copy of the candidate, and both `detail.projected_counts`
and the validation describe that staged board. When requested, compact
`detail.placement_validation` carries the same gate, scope and up to three blocking findings as
`validate_pcb_placement`. An envelope collision identifies both footprints through
`first.reference` and `second.reference`. Read `/detail/placement_validation` from
`detail_artifact` with `read_pcb_generation_artifact` in the workspace; `placement_validation.board_hash`
is its hash, not the candidate's. A real apply judges the same staged board before committing it.

`{"status": "not_requested", "reason": "validate_placement_clearance_mm_not_supplied"}` means no
gate ran. Nothing returns `gate.passed` for a board it did not evaluate.

### Deciding before committing

`preview_pcb_placement` returns the verdict, gate, moved count and an artifact. Read
`/moved_footprints` from that artifact for per-pad geometry, using the board directory as
`workspace_path`. Full returns `pcb_placement_preview.v1`.

| Field | Meaning |
|---|---|
| `verdict.placement_gate_passed` | The gate on the projected poses |
| `verdict.signal_distance_before_mm` / `_after_mm` / `_delta_mm` | What the move buys; negative delta is shorter |
| `moved_footprints[].pads_after` | Pad positions after a rotation change (`full`: `pads_before` too) |

`pads_after` is the rotation self-check. `rotation_deg` is counter-clockwise with y pointing
**down**, and a sign error produces a pose that reads plausible in degrees while putting every pad on
the wrong side. Check the pads before the pose reaches the board.

## The placement gate

`validate_pcb_placement` returns the gate, scope, per-check counts and up to three blocking
findings. Its artifact holds `pcb_placement_validation.v1`. Read a named finding list below
with its JSON Pointer and a field selection.

| Field | Meaning |
|---|---|
| `gate.passed` | The whole verdict. False when any blocking count is non-zero |
| `gate.*_count` | Blocking findings split by envelope collision, keepout, containment, hard constraint |
| `gate.envelope_collision_basis_counts` | Envelope collisions split by `envelope_basis` (below) |
| `gate.kicad_courtyard_overlap_count` | Envelope collisions whose bare courtyards overlap — the subset KiCad's own check would report |
| `pair_routability_findings[]` with `kind=lane_order_crossing` | Informative inter-lane inversions, minimum hopping set and improving rotations (absolute angles, fixed poses marked). Full includes via-only match-group predictions and reference-plane transitions. |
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
footprint silk graphic that protrudes from it**.

| Field (`placement_envelope`) | Meaning |
|---|---|
| `source` | The base outline: `courtyard`, `fab` or `pad_envelope` |
| `envelope_source` | What is enforced: `source` plus `+pads`, `+fab` and/or `+silk` when they protrude. Equal to `source` for a well-formed footprint |
| `polygon_roles` | One role per polygon: the base `source`, `pad:<number>`, `fab_body`, or `silk`. The bare courtyard is the `courtyard` members alone |
| `diagnostics[]` | `courtyard_smaller_than_pads` / `_fab` / `_silk` with `max_protrusion_mm` (and `pad_numbers`), and the advisory `courtyard_hugs_pads` with `max_margin_mm`: the courtyard is within 0.05 mm of the pad box on every side, so it almost certainly excludes the body. All are library defects; report them |

Members inside the base add nothing and are not stored. Footprint text (reference and value fields)
is never part of it. The same envelope drives the gate, `preview_pcb_placement`, the shortening pass
and the global layout and repair planners; the fan-out check ignores the fab-body and silk members,
because a track escapes under a body and under silk. `apply_pcb_placement_patch`'s inline gate and
the global layout and repair planners always include silk; pads and the fab body are never optional.

Every envelope finding says which layer of that union it needs:

| Field | Meaning |
|---|---|
| `envelope_basis` | `base_envelope`: the base outlines alone already fail. `pad_extension`: only once protruding pads join. `fab_extension`: only once the protruding fab body joins. `silk_extension`: only once protruding silk joins |
| `kicad_courtyard_overlap` | Whether the bare `F.CrtYd` outlines overlap at zero clearance — KiCad's own `courtyards_overlap` semantics. `null` when either footprint has no readable courtyard |
| `witness.first_polygon_role` / `second_polygon_role` | The member that realises the gap, e.g. `pad:25` against `courtyard` |

Every envelope and keepout finding carries the geometry needed to fix it in one move:

| Field | Meaning |
|---|---|
| `exact_separation_mm` | Signed polygon-to-polygon separation. Positive is a real gap; negative means the outlines already interpenetrate |
| `shortfall_mm` | How much of `required_gap_mm` is still owed. **This is the distance to move** |
| `witness.first_point_mm` / `second_point_mm` | The closest point pair — the exact place the two envelopes are too near |
| `witness.first_polygon_index` / `second_polygon_index` | Which member polygon is responsible, out of `*_polygon_count`; `*_polygon_role` names it |
| `bbox_separation_mm` | Broad-phase only; **never size a move from it** |

Size the move from `shortfall_mm` and take its direction from `witness`: for a non-convex envelope
(a module body plus antenna bar) the polygon index says whether the offender is against the body or
the antenna, while `bbox_separation_mm` can read as many millimetres of overlap for a part that is
clear.

Each footprint owns half the gap, so a pair must be `2 * clearance_mm` apart — echoed as
`scope.pair_clearance_mm`.

`scope` selects containment handling: `preboard` never checks it (a pre-board workspace legitimately
has no Edge.Cuts), `board` requires an outline and errors without one, `auto` (default) checks it
when the board has one and reports `scope.containment_skip_reason` when it does not. Pass the same
`placement_constraints` the workspace is bound to, or hard constraints will not be evaluated.

## Measure

`report_pcb_pad_connection_distances` returns `pcb_pad_distance_report.v1`:

- `connections[]` — sorted signal-first by descending distance. A compact row is
  `{rank, net, from: "U2.5", to: "U1.2", mm, role, long}`.
- `summary` — `connection_count`, `signal_connection_count`, `total_signal_distance_mm`,
  `max_signal_distance_mm`, `long_connection_count`, the threshold used, and `include_plane_nets`.
- `by_net[]` — one row per net: `{net, net_name, role, edge_count, total_mm, max_mm,
  longest_connection_rank}`, ordered signal-first by descending `total_mm`: "which net is worst
  overall". Rolled up over **every** connection, so totals stay honest when `connections[]` is
  truncated (`truncated`).
- `pad_bridging` — merge counts; only `full` inlines `owed_bridge_connections`.

`rank` identifies a row **within one `board_hash`**. It is not stable across a move: re-read the
report after applying a patch rather than carrying ranks over.

The report defaults `include_plane_nets` to `true` and the shortening pass to `false`; each echoes
the choice (`summary.include_plane_nets`, `objective.include_plane_nets`). Read the echo instead of
assuming either default.

## Shorten

`plan_pcb_pad_distance_refinement` plans; `refine_pcb_workspace_pad_distance(plan_id)` replays that
exact plan. Both return / embed `pcb_pad_distance_refinement.v1`:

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

`objective.improvement_mm` is the optimizer's own objective, not the report totals you compare
across rounds; compare `detail.distance_report_before` / `_after` instead. A real apply writes
`pad-distance-report.json`.

## Pose semantics

These are contract. Guessing either one wrong corrupts every pose in a batch, invisibly to DRC.

**A KiCad angle is counter-clockwise as drawn, and board files store y downwards.** Rotating local
footprint geometry to board coordinates is therefore:

```
x_board = x_origin + x·cos(θ) + y·sin(θ)
y_board = y_origin − x·sin(θ) + y·cos(θ)
```

This is a rotation by `−θ` in the raw matrix sense. Using `+θ` produces the mirror image of every
rotated footprint, which reads as plausible and is wrong.

**A footprint origin is not its envelope centre.** The origin is wherever the library author put it
(often pad 1 of a two-terminal switch, often off the body of a right-angle receptacle). `position`
moves the *origin*; `bbox` describes the *envelope*. The vector between them is `envelope_offset_mm`
on both `footprint_pose_compact` and `placement_envelope_compact`, in the footprint-local frame and
therefore independent of the current rotation. Place by

```
origin = desired_envelope_centre − rotate(envelope_offset_mm, θ)
```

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
is not itself symmetric about the mirror axis no rotation reproduces a mirrored land pattern; that
needs a side flip, which placement does not do. In practice:

- Two identical connectors on facing edges → `rotation_rule="opposed"`.
- A differential pair or a matched RC pair side by side → `rotation_rule="same"`.
- `mirror` is exact only when the land pattern is itself symmetric about the axis, or when the two
  parts are already on opposite board sides.

## Placement packet fields

`pcb_generation_input.v2` (workspace `generation_input`) carries the merged view directly. Read it
through the workspace artifact tools with an explicit non-root JSON Pointer; do not inline it.

| Field | Meaning |
|---|---|
| `pad_bridging` | Merge policy, counts, and `owed_bridge_connections` |
| `pad_distance_priority` | The top ranked connections, same ordering as the full report |
| `netlist[].nodes` | One node per merged terminal, each with `bridge_group_id` and `bridged_with` |
| `netlist[].bridged_nodes` | The collapsed same-footprint duplicates and the pad representing them |
| `component_blocks[].pads[].bridge_role` | `representative` or `bridged_duplicate` |
| `component_blocks[].allowed_rotation_codes` | The rotations a pose decision may use |

`component_blocks[].dimensions` is a **bounding box** of the enforced envelope, not an occupancy
envelope:

| Field | Meaning |
|---|---|
| `measure` | Always `axis_aligned_bounding_box` |
| `bbox_status` | Envelope quality (`exact` / `degraded`) |
| `envelope_shape` | `rectangle`, `convex_polygon`, `non_convex_polygon`, `multipolygon`, `bbox_only` |
| `bbox_fill_ratio` | Envelope area over bbox area. **The one number to check** |
| `envelope_area_mm2` | The actual polygon area (a pad overlapping the courtyard counts once) |
| `geometry_available_via` | Where to get the exact polygons |

`placement_envelope_compact` also returns each `footprint_keepouts[].placed_outline`.
`footprint_pose_compact` adds `envelope_source` only for a footprint whose courtyard does not cover
its own pads or silk — a cheap flag that the bbox there is wider than the courtyard.
